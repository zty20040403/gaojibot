"""Mid-turn scope loss with the real journal, fence and outbox."""
import asyncio
from types import SimpleNamespace
from unittest.mock import patch

from prometheus_client import CollectorRegistry

from src.plugins.ai_chat.adapters.qq_official.official_metrics import official_metrics
from src.plugins.ai_chat.adapters.qq_official.turn_platform import ExecutionFenceLost
from src.plugins.ai_chat.application.chat_orchestrator import ChatFailure
from src.plugins.ai_chat.execution_control import LeaseLost
from tests import qq_official_turn_fixture as fixture


class ScopeAbortTests(fixture.ConsumerTests):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.registry = CollectorRegistry()
        self.consumer.observer = official_metrics(self.registry)

    def aborts(self, outcome):
        return self.registry.get_sample_value('gaoji_qq_official_turn_aborts_total', {'outcome': outcome}) or 0

    async def test_retry_loses_renewal_again_notifies_once(self):
        async def expire(*args, **kwargs):
            self.f.query('UPDATE scope_leases SET expires_at=0')
            await asyncio.Event().wait()

        self.agent.side_effect = expire
        with patch('src.plugins.ai_chat.adapters.qq_official.turns.TURN_LEASE_SECONDS', 1):
            await asyncio.wait_for(self.consumer(self.f.inbox), 5)
        await self.consumer(self.f.inbox)  # A duplicate dispatch cannot send another notice.
        self.assertEqual(self.agent.await_count, 2)
        self.assertEqual((self.aborts('retried'), self.aborts('notified')), (1, 1))
        rows = self.f.query('SELECT body_json FROM deliveries')
        self.assertEqual(len(rows), 1)
        self.assertIn('刚才那条没回上，麻烦再说一次', rows[0]['body_json'])
        self.assertEqual(self.f.query('SELECT status FROM agent_turns'), [{'status': 'aborted'}])
        self.assertEqual(self.f.query('SELECT state FROM qq_official_turn_executions'), [{'state': 'cancelled'}])

    async def test_tool_loss_after_reply_fragment_never_replays_it(self):
        async def fragment(inbound, platform, text, **kwargs):
            await platform.send_fragment('TEST first part', 0)
            raise LeaseLost()

        self.agent.side_effect = fragment
        await self.consumer(self.f.inbox)
        self.agent.assert_awaited_once()
        self.assertEqual((self.aborts('retried'), self.aborts('notified')), (0, 1))
        rows = self.f.query('SELECT body_json FROM deliveries ORDER BY delivery_id')
        self.assertEqual(len(rows), 2)
        self.assertIn('TEST first part', rows[0]['body_json'])
        self.assertIn('刚才那条没回上，麻烦再说一次', rows[1]['body_json'])

    async def test_retry_uses_checkpoint_and_fences_old_handle(self):
        saved = {'resumable': True, 'cursor': 'TEST_CHECKPOINT'}
        attempts = []

        async def resume(inbound, platform, text, **kwargs):
            attempts.append(platform.execution)
            if len(attempts) == 1:
                await kwargs['checkpoint_sink'](saved)
                raise LeaseLost()
            self.assertEqual(kwargs['checkpoint_state'], saved)
            with self.f.tx() as cursor, self.assertRaises(ExecutionFenceLost):
                attempts[0].current(cursor, self.f.now)
            return 'TEST final'

        self.agent.side_effect = resume
        self.assertEqual((await self.consumer(self.f.inbox))['status'], 'handed_off')
        first, second = (binding.handle for binding in attempts)
        self.assertEqual(first.execution_id, second.execution_id)
        self.assertEqual(second.execution_revision, first.execution_revision + 1)
        self.assertGreater(second.lease_generation, first.lease_generation)

    async def test_tool_loss_without_checkpoint_starts_again(self):
        async def lose(inbound, platform, text, **kwargs):
            if self.agent.await_count == 1:
                await kwargs['checkpoint_sink']({'resumable': False})
                raise LeaseLost()
            self.assertIsNone(kwargs['checkpoint_state'])
            return 'TEST final'

        self.agent.side_effect = lose
        self.assertEqual((await self.consumer(self.f.inbox))['status'], 'handed_off')
        self.assertEqual(self.agent.await_count, 2)
        self.assertEqual(self.aborts('retried'), 1)
        self.assertEqual(len(self.f.query('SELECT * FROM deliveries')), 1)

    async def test_restart_does_not_reset_execution_retry_limit(self):
        async def lose(*args, **kwargs):
            if self.agent.await_count == 2:
                self.f.account_lease.close()
            raise LeaseLost()

        self.agent.side_effect = lose
        await self.consumer(self.f.inbox)
        self.assertEqual(self.agent.await_count, 2)
        self.assertEqual((self.aborts('retried'), self.aborts('abandoned')), (1, 1))
        execution, = self.f.query('SELECT execution_id FROM qq_official_turn_executions')
        self.f.account_lease = self.f.lease()
        self.consumer.token = self.f.account_lease.acquire()
        await self.consumer(SimpleNamespace(inbox_id=self.f.inbox, resuming_execution_id=execution['execution_id']))
        self.assertEqual(self.agent.await_count, 3)
        self.assertEqual((self.aborts('retried'), self.aborts('notified')), (1, 1))
        self.assertEqual(len(self.f.query('SELECT * FROM deliveries')), 1)

    async def test_retry_model_failure_uses_abort_notice_not_generic_error(self):
        self.agent.side_effect = [LeaseLost(), ChatFailure('TEST model failed', code='model_request')]
        self.assertEqual((await self.consumer(self.f.inbox))['status'], 'cancelled')
        await self.consumer(self.f.inbox)
        self.assertEqual(self.agent.await_count, 2)
        rows = self.f.query('SELECT body_json FROM deliveries')
        self.assertEqual(len(rows), 1)
        self.assertIn('刚才那条没回上，麻烦再说一次', rows[0]['body_json'])
        self.assertEqual((self.aborts('retried'), self.aborts('notified')), (1, 1))
        self.assertEqual(self.f.query('SELECT state,reason_code FROM qq_official_turn_executions'),
                         [{'state': 'cancelled', 'reason_code': 'scope_retry_failed'}])
        self.assertEqual(self.f.query('SELECT status FROM agent_turns'), [{'status': 'aborted'}])

    async def test_retry_unexpected_failure_also_notifies_once(self):
        self.agent.side_effect = [LeaseLost(), ValueError('TEST failed')]
        self.assertEqual((await self.consumer(self.f.inbox))['status'], 'cancelled')
        self.assertEqual(self.agent.await_count, 2)
        rows = self.f.query('SELECT body_json FROM deliveries')
        self.assertEqual(len(rows), 1)
        self.assertIn('刚才那条没回上，麻烦再说一次', rows[0]['body_json'])
        self.assertEqual((self.aborts('retried'), self.aborts('notified')), (1, 1))

    async def test_permission_loss_does_not_retry_or_notify_revoked_endpoint(self):
        async def revoke(*args, **kwargs):
            self.f.admitted = False
            raise LeaseLost()

        self.agent.side_effect = revoke
        self.assertEqual((await self.consumer(self.f.inbox))['status'], 'cancelled')
        self.agent.assert_awaited_once()
        self.assertEqual(self.aborts('abandoned'), 1)
        self.assertEqual(self.f.query('SELECT * FROM deliveries'), [])

    async def test_lost_account_leaves_checkpoint_for_new_owner(self):
        async def lose(*args, **kwargs):
            self.f.account_lease.close()
            raise LeaseLost()

        self.agent.side_effect = lose
        self.assertEqual((await self.consumer(self.f.inbox))['status'], 'cancelled')
        self.agent.assert_awaited_once()
        self.assertEqual((self.aborts('abandoned'), self.aborts('retried')), (1, 0))
        self.assertEqual(self.f.query('SELECT * FROM deliveries'), [])
        row, = self.f.query('SELECT state, checkpoint_json FROM qq_official_turn_executions')
        self.assertEqual(row['state'], 'executing')
        self.assertIsNotNone(row['checkpoint_json'])
