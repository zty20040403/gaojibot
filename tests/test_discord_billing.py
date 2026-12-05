"""Real Discord inbox/jobs/accounting; only the VM and model provider are fakes."""
import asyncio
from dataclasses import replace
from decimal import Decimal
import json
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from src.plugins.ai_chat.adapters.discord.background import background_agents
from src.plugins.ai_chat.adapters.discord.outbox import DiscordOutbox
from src.plugins.ai_chat.delivery import DeliveryStore
from src.plugins.ai_chat.llm_gateway import LLMGateway
from src.plugins.ai_chat.media.types import MediaDenied
from src.plugins.ai_chat.model_billing import ModelBilling
from src.plugins.ai_chat.model_catalog import ModelCatalog
from src.plugins.ai_chat.model_pricing import ModelPricing
from src.plugins.ai_chat.platform_types import AccountKey, ActorKey, EndpointKey
from tests.fake_discord import message
from tests.test_discord_adapter_inbox import InboxFixture
from tests.test_llm_gateway import FakeStream, stream_chunk
from tests.test_model_budget import completion
from tests.test_qq_official_turn_endtoend import OfficialTurnFixture
from tests.test_video_format import metadata_clip


class UsageProvider:
    """The real gateway, not this fake provider, persists usage and prices it."""
    def __init__(self):
        self.calls = []
        self.before_response = None

    async def create_completion(self, profile, **kwargs):
        self.calls.append((profile, kwargs))
        if self.before_response is not None:
            await self.before_response()
        if kwargs.get('stream'):
            return FakeStream(stream_chunk('TEST_REPLY'), stream_chunk(finish='stop'), completion(1000, 50, 600))
        response = completion(1000, 50, 600)
        response.choices = [SimpleNamespace(message=SimpleNamespace(content='TEST_VIDEO_SUMMARY'))]
        return response

    async def close(self):
        pass


class DiscordBillingTests(InboxFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.logger = Mock()
        self.app = OfficialTurnFixture.application(self)
        self.app.settings = replace(self.app.settings, video_profile='TEST_VIDEO')
        self.app.model_billing = ModelBilling(self.database)
        profile = replace(self.app.model_catalog.resolve('test'), pricing=ModelPricing('2', '0.2', '8'))
        video = replace(profile, name='TEST_VIDEO', max_input_tokens=4096, max_output_tokens=256,
                        capabilities=replace(profile.capabilities, video=True))
        self.app.model_catalog = ModelCatalog({p.name: p for p in (profile, video)}, default_profile='test')
        self.provider = UsageProvider()
        self.app.llm_gateway = LLMGateway({'openai-chat': self.provider}, catalog=self.app.model_catalog,
                                         fallback_enabled=False)
        self.addAsyncCleanup(self.app.llm_gateway.close)
        self.app.sandbox_manager = SimpleNamespace(ensure_default=AsyncMock(return_value={'sandbox_id': 'TEST_VM'}),
                                                   read_file=AsyncMock(return_value=metadata_clip()))
        self.endpoint = EndpointKey(self.account, 'group', 'TEST_GUILD/TEST_CHANNEL')
        self.accept('MESSAGE_CREATE', message())
        self.history = EndpointKey(self.account, 'group', 'TEST_HISTORY/TEST_CHANNEL')
        with self.store.transaction() as cursor:
            cursor.execute('UPDATE qq_official_endpoints SET canonical_scope_key=?,route_epoch=route_epoch+1 WHERE endpoint_key=?',
                           (self.history.scope.key, self.endpoint.key))
        self.accepted = self.accept('MESSAGE_CREATE', message(id='TEST_JOB_SOURCE', content='', attachments=[{
            'id': 'TEST_VIDEO', 'filename': 'TEST_VIDEO.mp4', 'size': 100, 'content_type': 'video/mp4',
            'url': 'https://example.invalid/TEST_VIDEO'}]))
        self.actor = ActorKey.parse(self.accepted.ingested.sender_actor_key)
        deliveries = DeliveryStore(self.database, recover_interrupted=False)
        self.addCleanup(deliveries.close)
        runtime = SimpleNamespace(store=self.store, jobs=self.jobs, _calls=self.app.db_call,
            outbox=DiscordOutbox(deliveries, admission=self.store.admitted), sender=None,
            services=SimpleNamespace(file_service=None))
        self.service = background_agents(runtime, self.token, self.app)
        self.addAsyncCleanup(self.service.close)
        event, = self.rows('SELECT * FROM qq_official_inbound_events WHERE inbox_id=?', (self.accepted.inbox_id,))
        route, = self.rows('SELECT * FROM qq_official_endpoints WHERE endpoint_key=?', (self.endpoint.key,))
        source = dict(account_key=self.account.key, endpoint_key=self.endpoint.key,
            actor_key=self.actor.key, scope_key=self.history.scope.key, source_execution_id=None,
            canonical_message_id=event['canonical_message_id'], native_message_id=event['native_message_id'],
            endpoint_generation=route['generation'], route_epoch=route['route_epoch'])
        with self.store.transaction() as cursor:
            self.row = self.service.store.submit(cursor, kind=self.service.kind, key='TEST_BILLING_JOB',
                source=source, task='TEST_TASK', title='TEST_TITLE', profile='test')
        self.job, = self.jobs.claim_due('TEST_WORKER', kinds=(self.service.kind,))
        self.row = self.service.store.start(self.job.job_id)
        self.arguments = {'message_handle': f"video#{event['canonical_message_id']}.0", 'path': '/work/TEST_VIDEO.mp4'}

    async def asyncSetUp(self):
        self.session = await self.service.session(self.row, self.job, AsyncMock())
        self.assertEqual(self.session.inbound.scope.key, self.history.scope.key)
        self.addAsyncCleanup(self.session.close)

    def assert_receipt(self, *, purpose, actor=None, linked=True, known=True):
        row, = self.rows('SELECT * FROM model_usage_calls')
        self.assertEqual((row['endpoint_key'], row['scope_key'], row['actor_key'], row['purpose'], row['background_job_id']),
                         (self.endpoint.key, self.endpoint.scope.key, (actor or self.actor).key, purpose,
                          self.job.job_id if linked else None))
        self.assertNotEqual(row['scope_key'], self.history.scope.key)
        self.assertIsNone(row['turn_id'])
        self.assertIsNotNone(row['finished_at'])
        self.assertEqual(row['cost_complete'], known)
        self.assertEqual(row['input_tokens'], 1000 if known else None)
        self.assertEqual(row['output_tokens'], 50 if known else None)
        self.assertEqual(row['cost_usd'], Decimal('0.00132') if known else 0)

    async def test_job_question_records_physical_source_and_real_job_link(self):
        with patch('src.plugins.ai_chat.agent_loop._runtime', return_value=(self.app.model_catalog, self.app.llm_gateway)):
            await self.service.ask_main(self.row, 'TEST_QUESTION')
        self.assert_receipt(purpose='background_agent')
        usage, = self.rows("SELECT * FROM usage_events WHERE source='background_agent'")
        self.assertEqual((usage['background_job_id'], usage['input_tokens'], usage['output_tokens']),
                         (self.job.job_id, 1000, 50))
        self.assertEqual(len(self.rows('SELECT * FROM delivery_plans')), 1)
        self.logger.exception.assert_not_called()

    async def test_container_wake_records_physical_endpoint_and_system_actor(self):
        with patch('src.plugins.ai_chat.agent_loop._runtime', return_value=(self.app.model_catalog, self.app.llm_gateway)):
            await self.service.container_wake(self.endpoint, 'TEST_WAKE', unit='TEST_UNIT')
        self.assert_receipt(purpose='background_agent', actor=self.identity.system_actor(self.endpoint), linked=False)
        usage, = self.rows("SELECT * FROM usage_events WHERE source='background_agent'")
        self.assertEqual((usage['scope_key'], usage['input_tokens']), (self.endpoint.scope.key, 1000))
        self.assertEqual(len(self.rows('SELECT * FROM delivery_plans')), 1)
        self.logger.exception.assert_not_called()

    async def test_video_tool_records_physical_source_and_does_not_bill_cached_result_twice(self):
        result = json.loads(await self.session.execute_tool('analyze_video', self.arguments))
        self.assertEqual((result['stored'], result['seconds']), (True, 3))
        self.assert_receipt(purpose='video')
        usage, = self.rows("SELECT * FROM usage_events WHERE source='video_analysis'")
        self.assertEqual((usage['background_job_id'], usage['input_tokens'], usage['output_tokens']),
                         (self.job.job_id, 1000, 50))
        note, = self.rows('SELECT * FROM message_media_notes')
        self.assertEqual((note['summary'], note['job_id']), ('TEST_VIDEO_SUMMARY', self.job.job_id))
        self.assertEqual(json.loads(await self.session.execute_tool('analyze_video', self.arguments)), result)
        self.assertEqual(len(self.provider.calls), 1)
        self.assertEqual(len(self.rows('SELECT * FROM model_usage_calls')), 1)

    async def test_job_cancelled_at_provider_keeps_usage_but_cannot_store_conclusion(self):
        async def cancel():
            await self.app.db_call(self.service.store.cancel, self.job.job_id, self.endpoint.key, self.actor.key)
        self.provider.before_response = cancel
        with self.assertRaises(asyncio.CancelledError):
            await self.session.execute_tool('analyze_video', self.arguments)
        self.assert_receipt(purpose='video')
        usage, = self.rows("SELECT * FROM usage_events WHERE source='video_analysis'")
        self.assertEqual((usage['input_tokens'], usage['output_tokens']), (1000, 50))
        self.assertEqual(self.rows('SELECT * FROM message_media_notes'), [])
        self.assertEqual(len(self.provider.calls), 1)

    async def test_double_cancel_during_real_settlement_drains_known_receipt(self):
        entered, release = Event(), Event()
        original = self.app.model_billing.finish
        def finish(*args):
            entered.set()
            if not release.wait(10):
                raise RuntimeError('TEST_SETTLEMENT_TIMEOUT')
            return original(*args)
        with patch.object(self.app.model_billing, 'finish', new=finish):
            task = asyncio.create_task(self.session.execute_tool('analyze_video', self.arguments))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                task.cancel()
                await asyncio.sleep(0)
                task.cancel()
                await asyncio.sleep(0)
                self.assertFalse(task.done())
                self.assertIsNone(self.rows('SELECT finished_at FROM model_usage_calls')[0]['finished_at'])
            finally:
                release.set()
                results = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)
        self.assertIsInstance(results[0], asyncio.CancelledError)
        self.assert_receipt(purpose='video')
        usage, = self.rows("SELECT * FROM usage_events WHERE source='video_analysis'")
        self.assertEqual((usage['input_tokens'], usage['output_tokens']), (1000, 50))
        self.assertEqual(self.rows('SELECT * FROM message_media_notes'), [])

    async def test_cancel_before_usage_keeps_unknown_bill_and_quota_blocks_another_call(self):
        entered, closed = asyncio.Event(), asyncio.Event()
        async def waiting():
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()
        self.provider.before_response = waiting
        task = asyncio.create_task(self.session.execute_tool('analyze_video', self.arguments))
        try:
            await asyncio.wait_for(entered.wait(), 5)
        finally:
            task.cancel()
            results = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)
        self.assertIsInstance(results[0], asyncio.CancelledError)
        self.assertTrue(closed.is_set())
        self.assert_receipt(purpose='video', known=False)
        usage, = self.rows("SELECT * FROM usage_events WHERE source='video_analysis_bound'")
        self.assertGreater(usage['input_tokens'], 0)
        self.assertGreater(usage['output_tokens'], 0)
        self.app.usage_store.set_override(self.history.scope.key, call_limit=1, input_limit=0, output_limit=0)
        with self.assertRaises(MediaDenied):
            await self.session.execute_tool('analyze_video', self.arguments)
        self.assertEqual(len(self.provider.calls), 1)
        self.assertEqual(len(self.rows('SELECT * FROM model_usage_calls')), 1)
        self.assertEqual(self.rows('SELECT * FROM message_media_notes'), [])


class DiscordOCRBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def test_standalone_ocr_has_a_guarded_budget_and_physical_source(self):
        from contextlib import nullcontext
        from src.plugins.ai_chat.adapters.discord.media import MediaConfig, MediaSession
        from src.plugins.ai_chat.model_budget import active_model_budget

        account = AccountKey('discord', 'TEST_APP', 'test')
        endpoint = EndpointKey(account, 'group', 'TEST_GUILD/TEST_CHANNEL')
        actor = ActorKey(account, 'user', '', 'TEST_USER')
        source = object()
        usage = SimpleNamespace(current=AsyncMock(), reserve=AsyncMock(), settle=AsyncMock())
        async def recognize(actual, *, resolver, fetcher):
            self.assertIs(actual, source)
            budget = active_model_budget()
            self.assertEqual((budget.max_tokens, budget.max_requests), (65536, 1))
            self.assertIs(budget.before_request, usage.current)
            self.assertIs(budget.reserve_request, usage.reserve)
            return 'TEST_OCR'

        session = MediaSession.__new__(MediaSession)
        session.service = SimpleNamespace(config=MediaConfig(), app=object(), fetcher=object(),
                                          vision=SimpleNamespace(recognize=recognize))
        session.inbound = SimpleNamespace(endpoint=endpoint, actor=actor)
        session.resolver = object()
        session.image_source = AsyncMock(return_value=source)
        session.current = AsyncMock(return_value={'journal_turn_id': 'TEST_TURN'})
        self.assertIsNone(active_model_budget())
        with patch('src.plugins.ai_chat.application.media_runtime.OCRUsage', return_value=usage), patch(
                'src.plugins.ai_chat.model_billing.scoped', return_value=nullcontext()) as scoped:
            self.assertEqual(await session.ocr({}), 'TEST_OCR')
        scoped.assert_called_once_with(session.service.app, endpoint, 'ocr', actor,
                                      turn_id='TEST_TURN', current=usage.current)
        usage.settle.assert_awaited_once()
        self.assertIsNone(active_model_budget())
