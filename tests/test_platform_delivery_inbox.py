"""The shared inbox and QQ evidence callbacks use one transaction cursor."""
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

from src.plugins.ai_chat.adapters.qq_official import inbox as qq_inbox
from src.plugins.ai_chat.platform_delivery import inbox as shared_inbox
from tests.qq_official_inbox_fixture import NOW, QQOfficialIngestTests


class InboxSeamTests(QQOfficialIngestTests):
    def test_pending_callbacks_share_the_locked_transaction_cursor(self):
        inbox_id = self.seed(mention=True, own_index='TEST_INDEX')
        calls = []
        with self.tx() as cursor, ExitStack() as patches:
            def on_cursor(name, callback):
                def call(actual, *args, **kwargs):
                    self.assertIs(actual, cursor)
                    calls.append(name)
                    return callback(actual, *args, **kwargs)
                return call

            for name in ('_ledger_values', '_record_index', 'ingest_control', '_allow_reply'):
                patches.enter_context(patch.object(qq_inbox, name, on_cursor(name, getattr(qq_inbox, name))))
            result = self.process(inbox_id, cursor=cursor)
            self.assertIsInstance(result, shared_inbox.IngestResult)
            self.assertTrue(result.reply_requested)
            self.assertEqual(calls, ['_ledger_values', '_record_index', 'ingest_control', '_allow_reply'])
            self.assertEqual(cursor.execute('SELECT COUNT(*) AS n FROM qq_official_message_indexes').fetchone()['n'], 1)
        self.assertEqual(self.count('messages'), 1)

    def test_pending_qq_evidence_failure_rolls_back_shared_ledger_writes(self):
        inbox_id = self.seed(own_index='TEST_INDEX')
        record_index = qq_inbox._record_index

        def fail_after_index(*args):
            record_index(*args)
            raise RuntimeError('TEST_QQ_EVIDENCE_FAILURE')

        with patch.object(qq_inbox, '_record_index', fail_after_index):
            with self.assertRaisesRegex(RuntimeError, 'TEST_QQ_EVIDENCE_FAILURE'):
                self.process(inbox_id)
        for table in ('messages', 'qq_official_messages', 'qq_official_message_indexes'):
            self.assertEqual(self.count(table), 0)
        row, = self.query('SELECT status,canonical_message_id,turn_text FROM qq_official_inbound_events WHERE inbox_id=?',
                         (inbox_id,))
        self.assertEqual((row['status'], row['canonical_message_id'], row['turn_text']), ('pending', None, None))
        self.assertEqual(self.process(inbox_id).status, 'processed')
        self.assertEqual(self.count('qq_official_message_indexes'), 1)

    def test_accept_qq_evidence_failure_also_rolls_back_checkpoint_and_aliases(self):
        store = qq_inbox.OfficialInboxStore(
            self.database, binding=SimpleNamespace(authority=None), ledger=self.ledger,
            clock=lambda: NOW, epoch_guard=self.guard,
        )
        self.addCleanup(store.close)
        session = 'TEST_SESSION'
        store.accept({'op': 0, 's': 0, 't': 'READY', 'd': {'session_id': session}},
                     token=self.token, session_id=session)
        frame = {'op': 0, 's': 1, 't': 'GROUP_MESSAGE_CREATE', 'id': 'TEST_EVENT',
                 'd': {'id': 'TEST_MESSAGE', 'group_openid': self.endpoint.native_conversation_id,
                       'author': {'member_openid': 'TEST_MEMBER'}, 'content': 'TEST body',
                       'message_scene': {'ext': {'msg_idx': 'TEST_INDEX'}}}}
        record_index = qq_inbox._record_index

        def fail_after_index(cursor, *args):
            record_index(cursor, *args)
            self.assertEqual(cursor.execute('SELECT durable_seq FROM qq_official_accounts').fetchone()['durable_seq'], 0)
            raise RuntimeError('TEST_QQ_EVIDENCE_FAILURE')

        with patch.object(qq_inbox, '_record_index', fail_after_index):
            with self.assertRaisesRegex(RuntimeError, 'TEST_QQ_EVIDENCE_FAILURE'):
                store.accept(frame, token=self.token, session_id=session)
        for table in ('messages', 'qq_official_messages', 'qq_official_message_indexes',
                      'qq_official_inbound_events', 'qq_official_inbound_dedup'):
            self.assertEqual(self.count(table), 0)
        self.assertEqual(self.count('qq_official_gateway_receipts'), 1)
        self.assertEqual(self.query('SELECT durable_seq FROM qq_official_accounts')[0]['durable_seq'], 0)
        result = store.accept(frame, token=self.token, session_id=session)
        self.assertEqual(result.ingested.status, 'processed')
        self.assertEqual(self.query('SELECT durable_seq FROM qq_official_accounts')[0]['durable_seq'], 1)

    def test_shared_dedup_keeps_qq_source_check_before_late_at_update(self):
        store = qq_inbox.OfficialInboxStore(
            self.database, binding=SimpleNamespace(authority=None), clock=lambda: NOW, epoch_guard=self.guard,
        )
        self.addCleanup(store.close)
        inbox_id = self.seed()
        self.process(inbox_id)
        row, = self.query('SELECT * FROM qq_official_inbound_events WHERE inbox_id=?', (inbox_id,))
        aliases = store._aliases(self.account, self.endpoint, 'TEST_LATE_EVENT', row['native_message_id'])
        with store.transaction() as cursor:
            store._save_aliases(cursor, self.account, aliases[1:], inbox_id, NOW)
        actor = qq_inbox._decode_pending(row, self.account)[1].actor
        from src.plugins.ai_chat.execution_control import MigrationDenied

        def require_source(cursor, source_id, **kwargs):
            self.assertEqual(source_id, inbox_id)
            self.assertEqual(kwargs, {'endpoint': self.endpoint, 'actor': actor, 'operation': 'ingest'})
            self.assertFalse(cursor.execute('SELECT trigger_requested FROM qq_official_inbound_events WHERE inbox_id=?',
                                           (inbox_id,)).fetchone()['trigger_requested'])
            self.assertEqual(cursor.execute('SELECT COUNT(*) AS n FROM qq_official_inbound_dedup').fetchone()['n'], 2)
            raise MigrationDenied('TEST_SOURCE_DENIED')

        store.source_authority = SimpleNamespace(require_inbox=require_source)
        with store.transaction() as cursor:
            result = store._duplicate(
                cursor, self.account, aliases, NOW, event_type='GROUP_AT_MESSAGE_CREATE',
                endpoint=self.endpoint, native_id=row['native_message_id'], actor=actor, trigger_requested=True,
                same_family=qq_inbox._same_event_family, matches_actor=qq_inbox._matches_actor,
                admission=store.admitted, require_source=store._require_source,
            )
        self.assertEqual((result.disposition, result.reason), ('duplicate', 'migration_route_unavailable'))
        after, = self.query('SELECT * FROM qq_official_inbound_events WHERE inbox_id=?', (inbox_id,))
        self.assertEqual(dict(after), dict(row))
