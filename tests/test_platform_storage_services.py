"""Physical endpoint accounting and sandbox ownership across accounts."""
from dataclasses import replace
from decimal import Decimal
import unittest

from src.plugins.ai_chat import conversation_config, daily_budgets, model_billing_views
from src.plugins.ai_chat.application.owned_sandbox import OwnedSandboxExecutor
from src.plugins.ai_chat.model_billing import BillingSource, ModelBilling
from src.plugins.ai_chat.model_pricing import ModelPricing
from src.plugins.ai_chat.model_usage import TokenUsage
from src.plugins.ai_chat.platform_delivery.store import AccountEndpointStore
from src.plugins.ai_chat.platform_types import AccountKey, ActorKey, EndpointKey
from tests.postgres_fixture import postgres_for_test
from tests.test_llm_gateway import profile
from tests.test_owned_sandbox import Binding, FakeManager


class PlatformStorageServicesTests(unittest.TestCase):
    def test_billing_and_settings_use_full_physical_endpoint(self):
        database = postgres_for_test(self)
        accounts = AccountEndpointStore(database)
        self.addCleanup(accounts.close)
        billing = ModelBilling(database, clock=lambda: 360000)
        endpoints = [EndpointKey(AccountKey('discord', app, 'test'), 'private', 'TEST_CHANNEL')
                     for app in ('TEST_DISCORD_APP', 'TEST_DISCORD_APP_2')]
        actors = [ActorKey(endpoint.account, 'user', '', 'TEST_USER') for endpoint in endpoints]
        for endpoint in endpoints:
            accounts.ensure_account(endpoint.account)
            with accounts.transaction() as cursor:
                accounts._endpoint(cursor, endpoint, 1)
        with billing.transaction() as cursor:
            conversation_config.change(cursor, endpoints[0], 'daily_budget_usd', '1', actor='TEST_ADMIN', now=360000)
        model = replace(profile('test', api_key='TEST_KEY'), pricing=ModelPricing('2', '0.2', '8'))
        call = billing.begin(BillingSource(endpoints[0], 'turn', actors[0]), model)
        self.assertTrue(billing.finish(call, TokenUsage(1000, 50, 600, 0)))
        with billing.transaction() as cursor:
            states = daily_budgets.read_many(cursor, endpoints, now=360000)
            self.assertEqual(states[endpoints[0].key].spent, Decimal('0.00132'))
            self.assertEqual(states[endpoints[0].key].limit, Decimal('1'))
            self.assertEqual(states[endpoints[1].key].spent, Decimal('0'))
            self.assertIsNone(states[endpoints[1].key].limit)
            self.assertEqual(model_billing_views.windows(cursor, endpoints[0], now=360000)[86400]['calls'], 1)
            self.assertEqual(model_billing_views.windows(cursor, endpoints[1], now=360000)[86400]['calls'], 0)
        with self.assertRaisesRegex(ValueError, 'actor_endpoint'):
            BillingSource(endpoints[1], 'turn', actors[0])

    def test_sandbox_owner_uses_endpoint_including_account(self):
        manager = FakeManager()
        endpoints = [EndpointKey(AccountKey('discord', app, 'test'), 'private', 'TEST_CHANNEL')
                     for app in ('TEST_DISCORD_APP', 'TEST_DISCORD_APP_2')]
        owners = []
        for endpoint in endpoints:
            actor = ActorKey(endpoint.account, 'user', '', 'TEST_USER')
            executor = OwnedSandboxExecutor(manager=manager, binding=Binding(endpoint=endpoint, actor=actor), delivery=None)
            owners.append(executor.owner)
        self.assertNotEqual(*owners)
