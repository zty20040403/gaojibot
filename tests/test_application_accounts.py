"""The account index locates existing services; it does not create a default account."""
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from src.plugins.ai_chat.adapters.qq_official.composition import start_account
from src.plugins.ai_chat.application.accounts import AccountRuntime, AccountServices
from src.plugins.ai_chat.platform_types import AccountKey
from src.plugins.ai_chat.runtime import AppContext
from src.plugins.ai_chat.application_diagnostics import start_application_diagnostics


class AccountTests(unittest.IsolatedAsyncioTestCase):
    def test_complete_account_keys_isolate_services_without_a_default(self):
        first = AccountKey('qq-official', 'TEST_A', 'test')
        second = AccountKey('qq-official', 'TEST_B', 'test')
        a = AccountRuntime(object(), object(), AccountServices())
        b = AccountRuntime(object(), object(), AccountServices())
        accounts = {first.key: a, second.key: b}
        self.assertIs(accounts[first.key], a)
        self.assertIs(accounts[second.key], b)
        self.assertIsNot(a.services, b.services)
        with self.assertRaises(KeyError):
            accounts[AccountKey('qq-official', 'TEST_MISSING', 'test').key]
        self.assertTrue({'official_runtime', 'official_host', 'official_observability', 'migration_service'}
            .isdisjoint(AppContext.__dataclass_fields__))

    async def test_diagnostics_bind_each_existing_account_entry(self):
        accounts = {}
        for name in ('TEST_A', 'TEST_B'):
            diagnostics = SimpleNamespace(start=AsyncMock())
            adapter = SimpleNamespace(register_diagnostics=Mock(return_value=diagnostics))
            accounts[AccountKey('qq-official', name, 'test').key] = AccountRuntime(adapter, object(), AccountServices())
        app = object()
        await start_application_diagnostics(app, SimpleNamespace(accounts=accounts))
        for entry in accounts.values():
            entry.adapter.register_diagnostics.assert_called_once_with(app, entry)
            entry.services.diagnostics.start.assert_awaited_once()

    async def test_qq_composition_registers_the_same_account_instances(self):
        key = AccountKey('qq-official', 'TEST_APP', 'test')
        host = SimpleNamespace(migration=SimpleNamespace(start_native=AsyncMock()),
            migration_factory=Mock(), files_factory=Mock(), media_factory=Mock(), background_factory=Mock())
        context = SimpleNamespace(accounts={}, database=object(), logger=Mock(),
            message_ledger=object(), turn_journal=object())
        made = []

        def build(config, database, *, services, on_initialized, **kwargs):
            runtime = SimpleNamespace(loaded=SimpleNamespace(account=key), outbox=object(), services=services)
            async def start():
                on_initialized(runtime)
                return True
            runtime.start = start
            made.append(runtime)
            return runtime

        config = SimpleNamespace(enabled=True, delivery=SimpleNamespace(file_link_ttl_seconds=3600))
        with patch('src.plugins.ai_chat.adapters.qq_official.composition.OfficialConfig.from_env', return_value=config), \
             patch('src.plugins.ai_chat.adapters.qq_official.composition.HostConfiguration.from_env',
                   return_value=SimpleNamespace(build=Mock(return_value=host))), \
             patch('src.plugins.ai_chat.adapters.qq_official.composition.OfficialRuntime', side_effect=build):
            self.assertTrue(await start_account(context, {}))
        entry = context.accounts[key.key]
        self.assertEqual(list(context.accounts), [key.key])
        self.assertIs(entry.adapter, made[0])
        self.assertIs(entry.delivery, made[0].outbox)
        self.assertIs(entry.services, made[0].services)
        self.assertIs(entry.services.host, host)
        host.migration.start_native.assert_awaited_once()

    async def test_shutdown_closes_each_account_before_shared_storage(self):
        events = []
        def closer(name):
            return AsyncMock(side_effect=lambda: events.append(name))
        context = object.__new__(AppContext)
        context.accounts = {}
        for name in ('TEST_A', 'TEST_B'):
            key = AccountKey('qq-official', name, 'test').key
            services = AccountServices(
                diagnostics=SimpleNamespace(close=closer(name + ':diagnostics')),
                host=SimpleNamespace(close=closer(name + ':host'),
                    migration=SimpleNamespace(close=closer(name + ':sessions'))))
            context.accounts[key] = AccountRuntime(SimpleNamespace(stop=closer(name + ':stop')), object(), services)
        context.background_tasks = SimpleNamespace(stop_all=AsyncMock(return_value=0))
        context.running_tasks = SimpleNamespace(cancel_all_and_wait=AsyncMock(return_value=0))
        context.job_gateway = SimpleNamespace(close=AsyncMock())
        context.gateway_router = SimpleNamespace(close=AsyncMock())
        context.db_call = SimpleNamespace(close=closer('shared:db_calls'))
        context.llm_gateway = SimpleNamespace(close=closer('shared:llm'))
        context.logger = Mock()
        context.database = None
        await context.shutdown()
        await context.shutdown()
        self.assertEqual(events, ['TEST_A:diagnostics', 'TEST_A:host', 'TEST_A:stop',
            'TEST_B:diagnostics', 'TEST_B:host', 'TEST_B:stop', 'TEST_A:sessions', 'TEST_B:sessions',
            'shared:db_calls', 'shared:llm'])
        self.assertEqual(context.accounts, {})
