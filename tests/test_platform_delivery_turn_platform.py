"""Shared turn handoff and progress ports do not require a QQ adapter."""
from contextlib import nullcontext
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

from src.plugins.ai_chat.platform_delivery.executions import ExecutionBinding
from src.plugins.ai_chat.platform_delivery.progress import ProgressContext, ProgressEmitter
from src.plugins.ai_chat.platform_delivery.turn_platform import PlatformBoundaryError, TurnPlatform
from src.plugins.ai_chat.platform_types import AccountKey, ActorKey, EndpointKey, InboundMessage
from src.plugins.ai_chat.message_ir import MessageBody, TextNode
from src.plugins.ai_chat.tools import progress
from src.plugins.ai_chat.tools.state import ToolContext


async def calls(function, *args):
    return function(*args)


class TestProgress(ProgressEmitter):
    key_prefix = 'TEST_PROGRESS:'
    max_chars = 12

    def _render(self, context, text):
        return NS(endpoint=context.endpoint, text=text)

    def _enqueue_failed(self, error):
        raise AssertionError(error)


class TestPolicy:
    pass


class TestPlatform(TurnPlatform):
    platform_name = 'TEST_PLATFORM'
    delivery_policy = TestPolicy
    progress_emitter = TestProgress

    def logical_key(self):
        return 'TEST_RESULT:' + self.execution.handle.execution_id

    def _parse_reply(self, cursor, text):
        return MessageBody((TextNode(0, text),))

    def _render(self, cursor, body):
        return NS(status='ready', body=body)

    _render_fragment = _render


class SharedTurnTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        account = AccountKey('TEST_PLATFORM', 'TEST_APP', 'test')
        self.endpoint = EndpointKey(account, 'group', 'TEST_CHANNEL')
        self.actor = ActorKey(account, 'user', '', 'TEST_ACTOR')
        self.source = InboundMessage(self.endpoint, self.actor, None, 'TEST_NATIVE', 'TEST display',
            '', MessageBody((TextNode(0, 'TEST question'),)), True, None, 1, None, route_epoch=2)
        self.handle = NS(execution_id='TEST_EXECUTION', endpoint=self.endpoint, actor=self.actor,
            scope_key=self.endpoint.scope.key, route_epoch=2, source_native_message_id='TEST_NATIVE',
            canonical_message_id=7, deadline_at=100, result_purpose='final')
        self.binding = ExecutionBinding(NS(account_key=account.key), self.handle, Mock())
        self.row = dict(state='executing', journal_turn_id=8, deadline_at=100)
        current = patch.object(ExecutionBinding, 'current', return_value=self.row)
        self.current = current.start()
        self.addCleanup(current.stop)
        self.cursor = Mock()
        self.cursor.execute.return_value.fetchone.return_value = dict(stopped=False, stop_generation=3)
        self.outbox = NS(deliveries=NS(transaction=lambda: nullcontext(self.cursor)), clock=lambda: 1,
            enqueue=Mock(return_value=NS(plan_id='TEST_PLAN', created=True)))
        self.wake = Mock()
        self.platform = TestPlatform(self.source, execution=self.binding, outbox=self.outbox,
            database_calls=calls, transport_state=lambda: None, sender_wake=self.wake, clock=lambda: 1)

    async def test_handoff_and_stream_use_bound_source_and_same_cursor(self):
        body = self.source.body
        self.assertEqual(self.platform.enqueue_reply(self.cursor, body, now=1), 'TEST_PLAN')
        first = self.outbox.enqueue.call_args.kwargs
        await self.platform.send_fragment('TEST fragment', 2)
        fragment = self.outbox.enqueue.call_args.kwargs
        self.assertEqual(first['logical_key'], 'TEST_RESULT:TEST_EXECUTION')
        self.assertEqual(fragment['logical_key'], 'TEST_RESULT:TEST_EXECUTION:stream:2')
        for queued in (first, fragment):
            self.assertIs(queued['transaction_cursor'], self.cursor)
            self.assertEqual(queued['requester'], self.actor)
            self.assertEqual(queued['source_scope_key'], self.endpoint.scope.key)
            self.assertEqual(queued['source_native_message_id'], 'TEST_NATIVE')
            self.assertEqual(queued['source_canonical_message_id'], 7)
            self.assertEqual((queued['turn_id'], queued['expires_at']), (8, 100))
        self.wake.assert_called_once_with()

    async def test_progress_uses_typed_execution_source_and_adapter_limit(self):
        context = self.platform._current_progress(self.cursor, 1)
        self.assertIsInstance(context, ProgressContext)
        self.assertEqual(context.source_key, 'execution:TEST_EXECUTION')
        self.assertEqual(await self.platform.progress.say('  TEST progress is long  '),
                         {'ok': True, 'status': 'enqueued'})
        queued = self.outbox.enqueue.call_args.kwargs
        self.assertEqual(queued['rendered'].text, 'TEST progres')
        self.assertTrue(queued['logical_key'].startswith('TEST_PROGRESS:'))
        self.assertIs(queued['transaction_cursor'], self.cursor)
        self.row['state'] = 'handed_off'
        with self.assertRaisesRegex(PlatformBoundaryError, 'progress_execution_unavailable'):
            self.platform._current_progress(self.cursor, 1)

    async def test_long_reply_defers_adapter_file_until_final_handoff(self):
        deferred = Mock()
        self.platform._render = Mock(return_value=NS(status='needs_attachment'))
        self.platform._long_reply = AsyncMock(return_value=('TEST summary', deferred))
        self.assertEqual(await self.platform.fit_reply('TEST whole answer'), 'TEST summary')
        self.platform._long_reply.assert_awaited_once_with('TEST whole answer', None, (100, 8, 3))
        self.assertEqual(self.platform.pending_media, [deferred])
        deferred.assert_not_called()
        self.outbox.enqueue.assert_not_called()

    async def test_say_tool_accepts_bound_port_without_platform_or_concrete_type_gate(self):
        port = NS(say=AsyncMock(return_value={'ok': True, 'status': 'enqueued'}))
        platform = NS(account=self.endpoint.account, progress=port, progress_enabled=True)
        context = ToolContext(NS(), inbound=self.source, platform=platform)
        self.assertTrue(progress.enabled(context))
        turn = NS(context=context, delivered=False)
        await progress.execute(turn, {'text': 'TEST update'})
        port.say.assert_awaited_once_with('TEST update')
        self.assertTrue(turn.delivered)
        platform.progress_enabled = False
        self.assertFalse(progress.enabled(context))
        platform.progress_enabled = True
        platform.progress = None
        self.assertFalse(progress.enabled(context))
        self.assertFalse(progress.enabled(ToolContext(NS(), platform=platform)))
