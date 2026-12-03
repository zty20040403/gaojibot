"""Adapter callbacks join the shared execution's journal/outbox transaction."""
import unittest

from src.plugins.ai_chat.platform_delivery import executions
from tests.qq_official_turn_fixture import ConsumerTests


class ExecutionSeamTests(unittest.IsolatedAsyncioTestCase):
    setUp = ConsumerTests.setUp
    asyncSetUp = ConsumerTests.asyncSetUp
    asyncTearDown = ConsumerTests.asyncTearDown

    def test_prepare_source_and_input_callbacks_share_claim_cursor_and_rollback(self):
        callbacks = []

        def load_input(cursor, **kwargs):
            callbacks.append(cursor)
            self.assertIsNone(cursor.execute('SELECT checkpoint_json FROM qq_official_turn_executions').fetchone()['checkpoint_json'])
            return self.consumer._load_input(cursor, **kwargs)

        def prepare_input(cursor, *args):
            callbacks.append(cursor)
            self.assertIsNotNone(cursor.execute('SELECT checkpoint_json FROM qq_official_turn_executions').fetchone()['checkpoint_json'])
            raise RuntimeError('TEST input preparation failed')

        with self.assertRaisesRegex(RuntimeError, 'TEST input preparation failed'):
            with self.outbox.deliveries.transaction() as cursor:
                executions.prepare_execution(cursor, token=self.f.token, inbox_id=self.f.inbox,
                    batch_ids=(), proactive_reason='', resuming_execution_id=None,
                    now=self.f.now, max_wait_seconds=self.outbox.max_wait_seconds,
                    admission=self.f.admission, journal=self.journal, load_input=load_input,
                    checkpointable=lambda _: True, prepare_input=prepare_input)
        self.assertEqual(len(callbacks), 2)
        self.assertIs(callbacks[0], callbacks[1])
        self.assertEqual(self.f.query('SELECT * FROM qq_official_turn_executions'), [])

    async def test_finish_rolls_back_journal_result_and_plan_when_later_media_fails(self):
        decision, inbound, _, _ = await self.calls(self.consumer._prepare, self.f.inbox, (), '', None)
        life = self.consumer._lifecycle(decision, inbound)
        turn_id = await life.begin(inbound=inbound, selected_profile=self.profile,
                                   objective='TEST objective', prompt_version='TEST')
        cursors = []

        def fail_after_reply(cursor):
            cursors.append(cursor)
            self.assertEqual(cursor.execute('SELECT status FROM agent_turns WHERE turn_id=?',
                (turn_id,)).fetchone()['status'], 'succeeded')
            self.assertEqual(cursor.execute('SELECT state FROM qq_official_turn_executions').fetchone()['state'], 'handed_off')
            self.assertEqual(cursor.execute('SELECT count(*) AS n FROM delivery_plans').fetchone()['n'], 1)
            raise RuntimeError('TEST later media failed')

        life.platform.pending_media.append(fail_after_reply)
        with self.assertRaisesRegex(RuntimeError, 'TEST later media failed'):
            await life.finish(turn_id=turn_id, status='succeeded', trace=None,
                final_text='TEST answer', error_code='', scope_key=inbound.scope.key)
        self.assertEqual(len(cursors), 1)
        self.assertEqual(self.f.query('SELECT status FROM agent_turns')[0]['status'], 'running')
        self.assertEqual(self.f.query('SELECT state FROM qq_official_turn_executions')[0]['state'], 'executing')
        self.assertEqual(self.f.query('SELECT * FROM delivery_plans'), [])
        self.assertEqual(self.f.query('SELECT * FROM deliveries'), [])
