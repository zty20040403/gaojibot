"""Discord composition uses the account index without an HTTP surface."""
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from src.plugins.ai_chat.adapters.discord.composition import start_account
from src.plugins.ai_chat.application.accounts import AccountRuntime, AccountServices
from src.plugins.ai_chat.application_diagnostics import start_application_diagnostics
from src.plugins.ai_chat.application_runtime import OfficialApplicationRuntime
from src.plugins.ai_chat.platform_types import AccountKey


class DiscordCompositionTests(unittest.IsolatedAsyncioTestCase):
    async def test_disabled_does_not_open_storage(self):
        with patch('src.plugins.ai_chat.adapters.discord.composition.DiscordRuntime') as runtime:
            self.assertFalse(await start_account(SimpleNamespace(database=None), {}))
            runtime.assert_not_called()

    async def test_registers_existing_runtime_and_cleans_up_after_failure(self):
        key = AccountKey('discord', 'TEST_APP', 'test')
        context = SimpleNamespace(database=object(), logger=Mock(), accounts={})
        config = SimpleNamespace(enabled=True)
        made = []

        def build(config, database, *, services, on_initialized, **kwargs):
            runtime = SimpleNamespace(loaded=SimpleNamespace(account=key), outbox=object(), services=services,
                                      stop=AsyncMock())
            async def start():
                on_initialized(runtime)
                if len(made) == 2:
                    raise RuntimeError('TEST_FAILURE')
                return True
            runtime.start = start
            made.append(runtime)
            return runtime

        with patch('src.plugins.ai_chat.adapters.discord.composition.DiscordConfig.from_env', return_value=config), \
             patch('src.plugins.ai_chat.adapters.discord.composition.DiscordRuntime', side_effect=build):
            self.assertTrue(await start_account(context, {}))
            entry = context.accounts[key.key]
            self.assertIs(entry.adapter, made[0])
            self.assertIs(entry.delivery, made[0].outbox)
            self.assertIs(entry.services, made[0].services)
            with self.assertRaisesRegex(RuntimeError, 'Discord account already registered'):
                await start_account(context, {})
            self.assertIs(context.accounts[key.key], entry)
            del context.accounts[key.key]
            made.clear()
            made.append(object())
            with self.assertRaisesRegex(RuntimeError, 'TEST_FAILURE'):
                await start_account(context, {})
        made[1].stop.assert_awaited_once()
        self.assertNotIn(key.key, context.accounts)

    async def test_application_starts_discord_after_qq_without_new_diagnostics(self):
        order = []
        async def qq(*args): order.append('qq')
        async def discord(*args): order.append('discord')
        async def background(*args, **kwargs): order.append('background')
        context = SimpleNamespace(model_catalog=object(), llm_gateway=object(), start_gateway=AsyncMock(), shutdown=AsyncMock())
        app = SimpleNamespace(state=SimpleNamespace())
        runtime = OfficialApplicationRuntime(object(), state_dir='.', cache_dir='.', project_root='.', env={}, logger=Mock())
        with patch('src.plugins.ai_chat.application_runtime.build_owned_context', new=AsyncMock(return_value=context)), \
             patch('src.plugins.ai_chat.application_runtime.ApplicationMaintenance.bind'), \
             patch('src.plugins.ai_chat.application_runtime.configure_llm_runtime'), \
             patch('src.plugins.ai_chat.application_runtime.register_http_surfaces'), \
             patch('src.plugins.ai_chat.adapters.qq_official.composition.start_account', new=qq), \
             patch('src.plugins.ai_chat.adapters.discord.composition.start_account', new=discord), \
             patch('src.plugins.ai_chat.application_runtime.start_background_tasks', new=background), \
             patch('src.plugins.ai_chat.application_diagnostics.start_application_diagnostics', new=AsyncMock()):
            await runtime.start(app)
        self.assertEqual(order, ['qq', 'discord', 'background'])
        self.assertIs(app.state.gaoji_context, context)
        adapter = SimpleNamespace(register_diagnostics=Mock(return_value=None))
        entry = AccountRuntime(adapter, object(), AccountServices())
        await start_application_diagnostics(object(), SimpleNamespace(accounts={'TEST_DISCORD': entry}))
        self.assertIsNone(entry.services.diagnostics)
