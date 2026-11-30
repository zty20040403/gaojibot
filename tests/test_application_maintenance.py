"""Nightly maintenance only prunes saved requests; the turn owns its memory."""
import asyncio
from datetime import datetime
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, call, patch

from src.plugins.ai_chat.application_maintenance import ApplicationMaintenance
from src.plugins.ai_chat.conversation_window import ConversationStore
from src.plugins.ai_chat.handler_constants import SHANGHAI_TZ
from tests.postgres_fixture import postgres_for_test


class ApplicationMaintenanceTests(unittest.IsolatedAsyncioTestCase):
    async def test_loop_only_prunes_requests_once_per_day_after_five(self):
        database = postgres_for_test(self, reset=True)
        store = ConversationStore(database)
        self.addCleanup(store.close)
        memory = '## 人\n- TEST_MEMBER：喜欢 Python（11-18 #42）\n'
        store.write_memory('TEST_SCOPE', memory)
        now = int(datetime(2026, 11, 18, 5, tzinfo=SHANGHAI_TZ).timestamp())
        for created_at in (now - 15 * 86400, now):
            with patch('src.plugins.ai_chat.conversation_window.time.time', return_value=created_at):
                store.record_request(turn_id=None, scope_key='TEST_SCOPE', model='TEST_MODEL', messages=[], tools=[])

        async def db_call(fn, *args, **kwargs):
            return fn(*args, **kwargs)

        context = SimpleNamespace(conversations=store, logger=Mock(), db_call=AsyncMock(side_effect=db_call))
        maintenance = ApplicationMaintenance()
        maintenance.bind(context)
        ticks = [datetime(2026, 11, day, hour, minute, tzinfo=SHANGHAI_TZ)
                 for day, hour, minute in ((18, 4, 59), (18, 5, 0), (18, 5, 10), (19, 4, 59), (19, 5, 0))]
        with patch('src.plugins.ai_chat.application_maintenance.datetime') as clock, \
                patch('src.plugins.ai_chat.application_maintenance.asyncio.sleep',
                      side_effect=[None, None, None, None, asyncio.CancelledError]) as sleep, \
                patch('src.plugins.ai_chat.conversation_window.time.time', return_value=now), \
                patch('src.plugins.ai_chat.agent_loop.ask_deepseek') as model:
            clock.now.side_effect = ticks
            with self.assertRaises(asyncio.CancelledError):
                await maintenance._nightly_loop()
        self.assertEqual(context.db_call.await_args_list, [call(store.prune_requests), call(store.prune_requests)])
        self.assertEqual(sleep.await_args_list, [call(600)] * 5)
        model.assert_not_called()
        context.logger.info.assert_called_once_with('Pruned 1 saved model request(s).')
        self.assertEqual(len(store.requests()), 1)
        self.assertEqual(store.memory('TEST_SCOPE'), memory)
