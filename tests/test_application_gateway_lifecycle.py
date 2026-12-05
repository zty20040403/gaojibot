"""Account lifecycle registration is independent of the shared gateway lifetime."""
import asyncio
from functools import partial
import logging
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from src.plugins.ai_chat.adapters.qq_official.vm_factory import vm_sessions
from src.plugins.ai_chat.application.gateway_router import GatewayRouter
from src.plugins.ai_chat.application.vm_lifecycle import VMLifecycle
from src.plugins.ai_chat.background_tools import workspace_owner
from src.plugins.ai_chat.platform_types import AccountKey, EndpointKey
from src.plugins.ai_chat.runtime import AppContext
from tests.qq_official_outbox_fixture import OutboxFixture


class ApplicationShutdownTests(unittest.IsolatedAsyncioTestCase):
    async def test_application_closes_router_after_accounts_and_gateway(self):
        events = []
        async def close(name):
            events.append(name)
        context = object.__new__(AppContext)
        manager = SimpleNamespace(conversation_lifecycle=None)
        router = GatewayRouter(None, None, manager, context)
        manager.conversation_lifecycle = router
        context.gateway_router = router
        context.accounts = {'TEST_ACCOUNT': SimpleNamespace(
            services=SimpleNamespace(diagnostics=None, host=None), adapter=SimpleNamespace(stop=AsyncMock(side_effect=partial(close, 'account'))))}
        context.background_tasks = SimpleNamespace(stop_all=AsyncMock(return_value=0))
        context.running_tasks = SimpleNamespace(cancel_all_and_wait=AsyncMock(return_value=0))
        context.job_gateway = SimpleNamespace(close=AsyncMock(side_effect=partial(close, 'gateway')))
        context.db_call = SimpleNamespace(close=AsyncMock(side_effect=partial(close, 'database')))
        context.llm_gateway = context.database = None
        context.logger = logging.getLogger(__name__)
        await context.shutdown()
        self.assertEqual(events, ['account', 'gateway', 'database'])
        self.assertTrue(router.closed)
        self.assertIsNone(manager.conversation_lifecycle)


class SharedLifecycleTests(OutboxFixture, unittest.IsolatedAsyncioTestCase):
    async def test_stopping_one_lifecycle_leaves_the_other_registered(self):
        second = AccountKey('qq-official', 'TEST_SECOND', 'test')
        endpoints = (self.endpoint, EndpointKey(second, 'group', 'TEST_OTHER'))
        self.provision(endpoints[1])
        tokens = (self.token, self.lease(second).acquire())
        async def calls(fn, *args):
            return await asyncio.to_thread(fn, *args)
        manager = SimpleNamespace(conversation_lifecycle=None)
        app = SimpleNamespace()
        router = app.gateway_router = GatewayRouter(self.database, calls, manager, app)
        manager.conversation_lifecycle = router
        lifecycles = []
        for token in tokens:
            sessions = vm_sessions(self.tx, token, private_admission=lambda *_: True, clock=lambda: self.now)
            lifecycle = VMLifecycle(sessions=sessions, manager=manager, calls=calls,
                gateway=SimpleNamespace(port=18640), logger=logging.getLogger(__name__),
                clock=lambda: self.now, runtime=object(), app=app,
                http_factory=lambda *_: SimpleNamespace(handle=AsyncMock()))
            lifecycle.restore = AsyncMock()
            lifecycle.ready = AsyncMock()
            lifecycle.api.authorize = AsyncMock()
            router.register_agent(token.account_key, object())
            await lifecycle.start()
            lifecycles.append(lifecycle)
        self.addAsyncCleanup(router.close)
        for lifecycle in lifecycles:
            self.addAsyncCleanup(lifecycle.close)
        await router.ready(workspace_owner(endpoints[0]), 's123450')
        lifecycles[0].ready.assert_awaited_once()
        await lifecycles[0].close()
        await router.ready(workspace_owner(endpoints[1]), 's123451')
        lifecycles[1].ready.assert_awaited_once()
        self.assertIs(manager.conversation_lifecycle, router)
        self.assertIsNone(router.accounts[endpoints[0].account.key].lifecycle)
        self.assertIs(router.accounts[endpoints[1].account.key].lifecycle, lifecycles[1])
