"""The application dispatches opaque VM credentials and workspace owners by account."""
import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from src.plugins.ai_chat.adapters.qq_official.vm_factory import vm_sessions
from src.plugins.ai_chat.application.gateway_router import GatewayRouter
from src.plugins.ai_chat.background_tools import workspace_owner
from src.plugins.ai_chat.platform_types import AccountKey, EndpointKey
from tests.qq_official_outbox_fixture import OutboxFixture
from tests.test_vm_credentials import BOOT


class GatewayRouterTests(OutboxFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        second = AccountKey('qq-official', 'TEST_SECOND', 'test')
        self.endpoints = [self.endpoint, EndpointKey(second, 'group', 'TEST_SECOND_GROUP')]
        self.provision(self.endpoints[1])
        lease = self.lease(second)
        tokens = [self.token, lease.acquire()]
        self.credentials = []
        for index, (endpoint, token) in enumerate(zip(self.endpoints, tokens)):
            sessions = vm_sessions(self.tx, token, private_admission=lambda *_: True, clock=lambda: self.now)
            self.credentials.append(sessions.issue(endpoint, f's12345{index}', BOOT, expected_route=(1, 1)))
        async def calls(func, *args):
            return await asyncio.to_thread(func, *args)
        self.manager = SimpleNamespace(conversation_lifecycle=None)
        self.router = GatewayRouter(self.database, calls, self.manager, object())
        self.manager.conversation_lifecycle = self.router
        self.lifecycles, self.agents = [], []
        for endpoint in self.endpoints:
            scope = SimpleNamespace(identity=SimpleNamespace(endpoint=endpoint))
            lifecycle = SimpleNamespace(api=SimpleNamespace(authorize=AsyncMock(return_value=scope)),
                http=SimpleNamespace(handle=AsyncMock(return_value=endpoint.key)),
                tool_session=Mock(), starting=AsyncMock(), ready=AsyncMock(), stopping=AsyncMock(return_value=True),
                failed=AsyncMock(), stopped=AsyncMock())
            agent = SimpleNamespace(billing=Mock(return_value=endpoint.key))
            self.router.register_agent(endpoint.account.key, agent)
            self.router.register_lifecycle(endpoint.account.key, lifecycle)
            self.lifecycles.append(lifecycle)
            self.agents.append(agent)
        self.addAsyncCleanup(self.router.close)

    async def test_two_accounts_remain_separate_after_one_closes(self):
        for endpoint, credential, lifecycle in zip(self.endpoints, self.credentials, self.lifecycles):
            account_key = endpoint.account.key
            channel = SimpleNamespace(source={'account_key': account_key})
            self.assertEqual(self.router.billing(channel), endpoint.key)
            scope = await self.router.authorize(credential.token, write=True)
            lifecycle.api.authorize.assert_awaited_once_with(credential.token, write=True)
            request = SimpleNamespace(state=SimpleNamespace(channel=scope))
            self.assertEqual(await self.router.handle(request), endpoint.key)
            self.router.tool_session(scope)
            lifecycle.tool_session.assert_called_once_with(scope)
            owner = workspace_owner(endpoint)
            for event in ('starting', 'ready', 'stopping', 'failed', 'stopped'):
                await getattr(self.router, event)(owner, 's123456')
                getattr(lifecycle, event).assert_awaited_once_with(owner, 's123456')
        first, second = self.endpoints
        self.router.unregister_lifecycle(first.account.key, self.lifecycles[0])
        self.router.unregister_agent(first.account.key, self.agents[0])
        with self.assertRaises(PermissionError):
            await self.router.authorize(self.credentials[0].token)
        scope = await self.router.authorize(self.credentials[1].token)
        self.assertEqual(scope.identity.endpoint, second)
        self.assertEqual(self.router.billing(SimpleNamespace(source={'account_key': second.account.key})), second.key)
        await self.router.ready(workspace_owner(second), 's123456')
        self.assertEqual(self.lifecycles[1].ready.await_count, 2)
