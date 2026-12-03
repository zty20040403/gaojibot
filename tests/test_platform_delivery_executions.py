"""Adapter callbacks join the shared execution's journal/outbox transaction."""
import unittest

from tests.qq_official_turn_fixture import ConsumerTests


class ExecutionSeamTests(unittest.IsolatedAsyncioTestCase):
    setUp = ConsumerTests.setUp
    asyncSetUp = ConsumerTests.asyncSetUp
    asyncTearDown = ConsumerTests.asyncTearDown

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
