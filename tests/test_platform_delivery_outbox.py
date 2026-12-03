"""Shared enqueue/prepare and QQ hooks keep a single transaction cursor."""
from contextlib import ExitStack, contextmanager
from types import SimpleNamespace
from unittest.mock import patch

from src.plugins.ai_chat.adapters.qq_official import plans
from src.plugins.ai_chat.adapters.qq_official.identity_store import observe_ready
from src.plugins.ai_chat.adapters.qq_official.renderer import render_plan
from src.plugins.ai_chat.adapters.qq_official.send_store import OfficialSendStore
from src.plugins.ai_chat.delivery import DeliveryStore
from src.plugins.ai_chat.message_ir import MessageBody, TextNode
from src.plugins.ai_chat.platform_delivery import outbox
from tests.qq_official_outbox_fixture import OutboxFixture


class OutboxSeamTests(OutboxFixture):
    def setUp(self):
        super().setUp()
        self.deliveries = DeliveryStore(self.database)
        self.addCleanup(self.deliveries.close)
        self.store = OfficialSendStore(self.deliveries, admission=lambda c, e, a: True,
                                       clock=lambda: self.now)
        self.request = dict(rendered=render_plan(MessageBody((TextNode(0, 'TEST body'),)), self.endpoint),
            requester=self.actor, logical_key='TEST_PLAN', source_scope_key=self.endpoint.scope.key,
            expires_at=self.now + 200)
        with self.tx() as cursor:
            observe_ready(cursor, self.token, {'op': 0, 't': 'READY', 'd': {
                'session_id': 'TEST_SESSION', 'user': {'id': 'TEST_BOT', 'bot': True}}}, self.now)

    def test_enqueue_callbacks_and_source_check_join_the_caller_transaction(self):
        shared_enqueue = outbox.enqueue_plan
        calls = []
        with self.tx() as cursor:
            def enqueue(actual, **request):
                self.assertIs(actual, cursor)
                for name in ('authorize', 'conversation'):
                    callback = request[name]

                    def on_cursor(actual, *args, callback=callback, name=name):
                        self.assertIs(actual, cursor)
                        calls.append(name)
                        return callback(actual, *args)

                    request[name] = on_cursor
                return shared_enqueue(actual, **request)

            def source(actual, **request):
                self.assertIs(actual, cursor)
                calls.append('source')
                self.assertEqual(request['operation'], 'enqueue')
                self.assertEqual(actual.execute('SELECT COUNT(*) AS n FROM deliveries').fetchone()['n'], 1)
                return True

            self.store.source_guard = source
            with patch.object(plans.outbox, 'enqueue_plan', enqueue):
                ref = self.store.enqueue(self.token, **self.request, transaction_cursor=cursor)
            self.assertTrue(ref.created)
            self.assertEqual(calls, ['authorize', 'conversation', 'source'])

    def test_media_callback_failure_rolls_back_plan_and_parts(self):
        with patch.object(self.store, '_media_content', side_effect=RuntimeError('TEST_MEDIA_FAILURE')):
            with self.assertRaisesRegex(RuntimeError, 'TEST_MEDIA_FAILURE'):
                self.store.enqueue_media(self.token, endpoint=self.endpoint, requester=self.actor,
                    filename='TEST.txt', sha256='a' * 64, byte_size=4, mime='text/plain',
                    uploaded=SimpleNamespace(file_info='TEST_FILE_INFO'), logical_key='TEST_MEDIA',
                    source_scope_key=self.endpoint.scope.key, expires_at=self.now + 200)
        for table in ('delivery_plans', 'deliveries'):
            self.assertEqual(self.query(f'SELECT COUNT(*) AS n FROM {table}')[0]['n'], 0)

    def test_prepare_hooks_join_locked_transaction_and_failure_rolls_back_attempt(self):
        ref = self.store.enqueue(self.token, **self.request)
        calls = []
        transaction = self.deliveries.transaction

        @contextmanager
        def tracked():
            with transaction() as cursor, ExitStack() as patches:
                for name in ('_prepare_target', '_conversation_permitted', '_prepare_authorized',
                             '_prepare_payload', 'begin_attempt'):
                    callback = getattr(self.store, name)

                    def on_cursor(actual, *args, callback=callback, name=name, **kwargs):
                        self.assertIs(actual, cursor)
                        calls.append(name)
                        result = callback(actual, *args, **kwargs)
                        if name == 'begin_attempt':
                            raise RuntimeError('TEST_ATTEMPT_FAILURE')
                        return result

                    patches.enter_context(patch.object(self.store, name, on_cursor))
                yield cursor

        with patch.object(self.deliveries, 'transaction', tracked):
            with self.assertRaisesRegex(RuntimeError, 'TEST_ATTEMPT_FAILURE'):
                self.store.prepare(self.token, ref.delivery_ids[0], send_mode='proactive')
        self.assertEqual(calls, ['_prepare_target', '_conversation_permitted', '_prepare_authorized',
                                 '_prepare_payload', 'begin_attempt'])
        self.assertEqual(self.query('SELECT COUNT(*) AS n FROM delivery_attempts')[0]['n'], 0)
        row = self.query('SELECT status,attempts,current_attempt_id FROM deliveries')[0]
        self.assertEqual((row['status'], row['attempts'], row['current_attempt_id']), ('pending', 0, None))
