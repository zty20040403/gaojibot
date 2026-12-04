"""Commands use actual platform identity and explicit host policy, with no SDK."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from src.plugins.ai_chat.application.commands import (
    CommandPolicy, CommandResult, CommandServices, ParsedCommand, dispatch_command, parse_command,
)
from src.plugins.ai_chat.conversation_keys import conversation_key
from src.plugins.ai_chat.conversation_scope import ConversationScope
from src.plugins.ai_chat.message_ir import MessageBody
from src.plugins.ai_chat.model_preferences import ModelPreferenceStore
from src.plugins.ai_chat.platform_types import AccountKey, ActorKey, EndpointKey, InboundMessage
from src.plugins.ai_chat.tasks import RunningTaskRegistry


def message(*, app="app-A", environment="test", group="group-A", user="opaque-member", scope=None):
    account = AccountKey("qq-official", app, environment)
    endpoint = EndpointKey(account, "private" if group is None else "group", user if group is None else group)
    actor = ActorKey(account, "c2c_user" if group is None else "group_member", "" if group is None else group, user)
    return InboundMessage(endpoint, actor, "event", "opaque-message", "User", "member", MessageBody(),
        True, None, 100, None, canonical_scope=scope)


class CommandParsingTests(unittest.TestCase):
    def test_known_aliases_and_opaque_binding_secret(self):
        for text, name in (("/模型 profile", "model"), ("!reasoning 高", "effort"),
                           ("/ps", "task"), ("/取消任务 t45", "cancel"), ("/帮助", "help"), ("!config", "config")):
            self.assertEqual(parse_command(text).name, name)
        parsed = parse_command("/bind SECRET-WITH-NONNUMERIC-IDENTITY")
        self.assertEqual(parsed.argument, "SECRET-WITH-NONNUMERIC-IDENTITY")
        self.assertNotIn("SECRET", repr(parsed))
        self.assertIsNone(parse_command("ordinary text"))
        self.assertIsNone(parse_command("/unknown secret"))
        self.assertFalse(parse_command("/bind " + "x" * 4097).valid)


class PlatformCommandTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.models = ModelPreferenceStore(root / "models.json")
        self.efforts = ModelPreferenceStore(root / "efforts.json")
        self.registry = RunningTaskRegistry()
        self.workers = []
        self.policy = CommandPolicy(models=("approved-A", "approved-B"), efforts=("low", "high"),
            default_model="approved-A", default_effort="low", allow_model_read=True,
            allow_model_change=True, allow_effort_read=True, allow_effort_change=True)
        self.services = CommandServices(self.registry, self.models, self.efforts, lambda _: self.policy)

    async def asyncTearDown(self):
        for task in self.workers:
            task.cancel()
        await asyncio.gather(*self.workers, return_exceptions=True)

    async def run_command(self, text, inbound=None, services=None):
        return await dispatch_command(parse_command(text), inbound or message(), services=services or self.services)

    async def start(self, inbound, summary):
        ready = asyncio.get_running_loop().create_future()
        async def worker():
            info = self.registry.register_inbound(conversation_id=conversation_key(inbound), inbound=inbound, summary=summary)
            ready.set_result(info)
            try:
                await asyncio.Event().wait()
            finally:
                self.registry.finish(info.task_id)
        task = asyncio.create_task(worker())
        self.workers.append(task)
        return await ready, task

    async def test_status_is_a_billing_command_not_an_alias_for_task_or_foreign_query(self):
        self.assertEqual(parse_command('/status').name,'status')
        self.assertEqual((await self.run_command('/status')).status,'unavailable')
        self.assertNotIn('/status',(await self.run_command('/help')).text)
        callback = Mock(return_value=CommandResult('ok','TEST_BILLING'))
        services = replace(self.services,status=callback)
        self.assertIn('/status',(await self.run_command('/help',services=services)).text)
        text = (await self.run_command('/status',services=services)).text
        self.assertIn('TEST_BILLING',text)
        self.assertIn('本人',text)
        self.assertEqual((await self.run_command('/status TEST_OTHER',services=services)).status,'syntax')
        self.assertEqual(callback.call_count,1)
        self.assertEqual((await self.run_command('/task')).status,'ok')

    async def test_config_requires_native_host_callback_and_is_advertised_only_when_available(self):
        self.assertEqual((await self.run_command('/config')).status,'unavailable')
        self.assertNotIn('/config',(await self.run_command('/help')).text)
        callback = Mock(return_value=CommandResult('ok','TEST_CONFIG'))
        services = replace(self.services,config=callback)
        self.assertIn('/config',(await self.run_command('/help',services=services)).text)
        self.assertEqual((await self.run_command('/config image_daily_limit 0',services=services)).text,'TEST_CONFIG')
        self.assertEqual(callback.call_args.args[1].argument,'image_daily_limit 0')

    async def test_help_is_one_heading_with_described_code_span_commands(self):
        callback = Mock(return_value=CommandResult('ok'))
        services = replace(self.services, persona=callback, memory=callback, clear=callback,
            browser=callback, config=callback, status=callback, background=callback, conversation_control=callback)
        text = (await self.run_command('/help', services=services)).text
        self.assertTrue(text.startswith('## 可用命令\n\n'))
        self.assertEqual(sum(line.startswith('## ') for line in text.splitlines()), 1)
        syntaxes = ('/help', '/bind', '/model', '/effort', '/usage', '/task', '/cancel [运行任务ID]',
            '/persona', '/memory', '/clear', '/logins', '/logout <域名>', '/config', '/status',
            '/bgmodel', '/stop', '/start', '/kill')
        for syntax in syntaxes:
            self.assertRegex(text, rf'(?m)^- `{re.escape(syntax)}`：.+$')
        self.assertNotIn('、/model', text)

    async def test_model_markdown_groups_families_and_preserves_order_within_each(self):
        models = ('gemini-TEST_B', 'gpt-TEST_A', 'claude-TEST_A', 'gemini-TEST_A', 'gpt-TEST_B',
            'deepseek-TEST_A', 'qwen-TEST_A', 'codex-TEST_A')
        policy = replace(self.policy, models=models, default_model='gemini-TEST_A')
        text = (await self.run_command('/model', services=replace(self.services, host_policy=lambda _: policy))).text
        self.assertTrue(text.startswith('## 当前模型\n\n`gemini-TEST_A`\n\n## 可用模型\n\n'))
        self.assertIn('**gemini**\n\n- `gemini-TEST_B`\n- `gemini-TEST_A`（当前）', text)
        self.assertIn('**gpt**\n\n- `gpt-TEST_A`\n- `gpt-TEST_B`', text)
        for family in ('claude', 'deepseek', 'qwen', 'codex'):
            self.assertIn(f'**{family}**\n\n- `{family}-TEST_A`', text)
        self.assertEqual(text.count('（当前）'), 1)
        self.assertTrue(text.endswith('用 `/model <名字>` 切换'))

    async def test_effort_markdown_marks_manual_or_auto_selection(self):
        await self.run_command('/effort high')
        text = (await self.run_command('/effort')).text
        self.assertIn('## 可用推理强度\n\n- `low`\n- `high`（当前）\n- `auto`', text)
        await self.run_command('/effort auto')
        policy = replace(self.policy, auto_effort=True)
        text = (await self.run_command('/effort', services=replace(self.services, host_policy=lambda _: policy))).text
        self.assertIn('闲聊 `medium` / 提问 `low`', text)
        self.assertIn('- `auto`（当前）', text)

    async def test_task_title_is_literal_and_cancel_stays_one_line(self):
        info, _ = await self.start(message(), '# TEST_TITLE - TEST_ITEM `TEST_CODE`')
        text = (await self.run_command('/task')).text
        self.assertTrue(text.startswith('## 当前入口的本人运行任务\n\n'))
        self.assertIn(f'- `{info.task_id}` · ', text)
        self.assertIn('>     # TEST_TITLE - TEST_ITEM `TEST_CODE`', text)
        result = await self.run_command(f'/cancel {info.task_id}')
        self.assertEqual(result.text, f'已请求停止任务 `{info.task_id}`。')
        self.assertNotIn('\n', result.text)

    async def test_missing_host_policy_and_platform_owner_cannot_change_models(self):
        inbound = replace(message(), platform_role="owner")
        services = replace(self.services, host_policy=None)
        for text in ("/model", "/model approved-B", "/model group approved-B", "/effort high"):
            self.assertEqual((await self.run_command(text, inbound, services)).status, "denied")
        self.assertEqual(self.models.items(), [])
        self.assertEqual(self.efforts.items(), [])
        self.assertEqual((await self.run_command("/model group approved-B", inbound)).status, "denied")
        self.assertEqual(self.models.items(), [])

    async def test_personal_setting_isolation_covers_all_identity_dimensions(self):
        # Deliberately alias all histories: personal identity remains distinct.
        scope = ConversationScope("onebot-v11", "group", "123")
        inputs = [message(scope=scope), message(app="B", scope=scope), message(environment="sandbox", scope=scope),
                  message(group="B", scope=scope), message(group=None, scope=scope), message(user="other", scope=scope)]
        self.assertEqual((await self.run_command("/model approved-B", inputs[0])).status, "ok")
        self.assertEqual((await self.run_command("/effort 高", inputs[0])).status, "ok")
        for other in inputs[1:]:
            self.assertIsNone(self.models.get_explicit(conversation_key(other)))
            self.assertIsNone(self.efforts.get_explicit(conversation_key(other)))
        self.assertEqual(self.models.get_explicit(conversation_key(inputs[0])), "approved-B")
        self.assertEqual(self.efforts.get_explicit(conversation_key(inputs[0])), "high")
        self.assertEqual((await self.run_command("/model arbitrary-server-model", inputs[0])).status, "denied")
        self.assertEqual((await self.run_command("/effort max", inputs[0])).status, "denied")
        await self.run_command("/model reset", inputs[0])
        await self.run_command("/effort default", inputs[0])
        self.assertIsNone(self.models.get_explicit(conversation_key(inputs[0])))
        self.assertIsNone(self.efforts.get_explicit(conversation_key(inputs[0])))

    async def test_shared_model_a_group_sets_its_own_and_private_sets_the_global(self):
        member = replace(self.policy, allow_model_change=False, shared_model=True, default_model="approved-B")
        admin = replace(member, allow_group_default=True)
        owner = replace(self.policy, shared_model=True, allow_group_default=True)
        group, private = message(), message(group=None)

        def run(text, inbound, policy):
            return self.run_command(text, inbound, replace(self.services, host_policy=lambda _: policy))

        result = await run("/model", group, member)
        self.assertIn("## 当前模型\n\n`approved-B`（本群未单独设置，跟随全局）", result.text)
        result = await run("/model approved-A", group, member)
        self.assertEqual((result.status, result.text), ("denied", "本群模型只有 bot 主人和群主、管理员能改，其他人只能查看。"))
        result = await run("/model approved-A", group, admin)
        self.assertEqual(result.text, "已设置本群模型：`approved-A`。")
        self.assertEqual(self.models.get_scope_default(group.endpoint.scope), "approved-A")
        self.assertIsNone(self.models.get_global_default())
        self.assertIsNone(self.models.get_explicit(conversation_key(group)))
        self.assertNotIn("未单独设置", (await run("/model", group, member)).text)
        await run("/model 默认", group, admin)
        self.assertIsNone(self.models.get_scope_default(group.endpoint.scope))

        result = await run("/model approved-A", private, admin)
        self.assertEqual((result.status, result.text), ("denied", "全局模型由宿主 owner 设置，其他人只能查看。"))
        result = await run("/model approved-B", private, owner)
        self.assertEqual(result.text, "已设置全局模型：`approved-B`。")
        self.assertEqual(self.models.get_global_default(), "approved-B")
        # Effort stays personal.
        self.assertEqual((await run("/effort high", group, member)).status, "ok")
        await run("/model reset", private, owner)
        self.assertIsNone(self.models.get_global_default())

    def test_a_group_default_wins_over_the_global_model(self):
        group = ConversationScope("onebot-v11", "group", "123")
        private = ConversationScope("onebot-v11", "private", "456")
        self.models.set_global_default("approved-A")
        self.assertEqual(self.models.get_conversation_default(private), "approved-A")
        self.assertEqual(self.models.get_conversation_default(group), "approved-A")
        self.models.set_scope_default(group, "approved-B")
        self.assertEqual(self.models.get_conversation_default(group), "approved-B")

    async def test_explicit_group_policy_changes_actual_endpoint_only(self):
        alias = ConversationScope("onebot-v11", "group", "123")
        inbound = replace(message(scope=alias), platform_role="member")
        services = replace(self.services, host_policy=lambda _: replace(self.policy, allow_group_default=True))
        self.assertEqual((await self.run_command("/model group approved-B", inbound, services)).status, "ok")
        self.assertEqual((await self.run_command("/effort group high", inbound, services)).status, "ok")
        self.assertEqual(self.models.get_scope_default(inbound.endpoint.scope), "approved-B")
        self.assertEqual(self.efforts.get_scope_member_default(inbound.endpoint.scope), "high")
        self.assertIsNone(self.models.get_scope_default(alias))
        self.assertIsNone(self.efforts.get_scope_member_default(alias))
        self.assertEqual((await self.run_command("/model group approved-A", message(group=None), services)).status, "denied")
        await self.run_command("/model group reset", inbound, services)
        self.assertIsNone(self.models.get_scope_default(inbound.endpoint.scope))

    async def test_revoked_saved_model_not_disclosed_by_list(self):
        inbound = message()
        self.models.set(conversation_key(inbound), "hidden-server-profile")
        result = await self.run_command("/model", inbound)
        self.assertNotIn("hidden-server-profile", result.text)
        self.assertIn("approved-A", result.text)
        self.assertEqual((await self.run_command("/model", services=replace(self.services, host_policy=lambda _: CommandPolicy()))).status, "denied")

    async def test_task_visibility_and_cancel_require_exact_endpoint_actor(self):
        alias = ConversationScope("onebot-v11", "group", "123")
        owner = replace(message(scope=alias), platform_role="owner")
        outsiders = [message(app="B", scope=alias), message(environment="sandbox", scope=alias),
                     message(group="B", scope=alias), message(group=None, scope=alias), message(user="other", scope=alias)]
        own, worker = await self.start(owner, "own task")
        foreign = [await self.start(item, f"foreign secret {index}") for index, item in enumerate(outsiders)]
        result = await self.run_command("/task status", owner)
        self.assertIn(own.task_id, result.text)
        self.assertNotIn("foreign secret", result.text)
        for info, other_worker in foreign:
            self.assertEqual((await self.run_command(f"/task {info.task_id}", owner)).status, "not_found")
            self.assertEqual((await self.run_command(f"/cancel {info.task_id}", owner)).status, "not_found")
            self.assertEqual(other_worker.cancelling(), 0)
        for bad in ("t999", "task#1", "opaque-wrong-id"):
            self.assertEqual((await self.run_command(f"/cancel {bad}", owner)).status, "not_found")
            self.assertEqual(worker.cancelling(), 0)
        self.assertEqual((await self.run_command("/task do a new background job", owner)).status, "unsupported")
        self.assertEqual((await self.run_command(f"/task cancel {own.task_id}", owner)).status, "ok")
        self.assertEqual(worker.cancelling(), 1)

    async def test_cancel_without_id_only_cancels_requesters_latest(self):
        first, first_worker = await self.start(message(), "first")
        second, second_worker = await self.start(message(), "second")
        _, foreign_worker = await self.start(message(user="other"), "foreign")
        result = await self.run_command("/cancel")
        self.assertIn(second.task_id, result.text)
        self.assertNotIn(first.task_id, result.text)
        self.assertEqual(first_worker.cancelling(), 0)
        self.assertEqual(second_worker.cancelling(), 1)
        self.assertEqual(foreign_worker.cancelling(), 0)

    async def test_binding_usage_unknown_and_legacy_escape_are_explicit(self):
        inbound = message()
        secret = "UNPRINTED_BINDING_SECRET"
        result = await self.run_command("/bind " + secret, inbound)
        self.assertEqual(result.status, "unavailable")
        self.assertNotIn(secret, result.text)
        self.assertEqual((await self.run_command("/usage")).status, "unavailable")
        result = await self.run_command("/unknown")
        self.assertEqual(result.status, "unknown")
        self.assertFalse(result.handled)
        usage = Mock(return_value=CommandResult("ok", "usage for actual endpoint"))
        result = await self.run_command("/usage", inbound, replace(self.services, usage=usage))
        self.assertEqual(result.text, "usage for actual endpoint")
        usage.assert_called_once_with(inbound, ParsedCommand("usage"))
        binding = Mock(side_effect=RuntimeError(secret))
        result = await self.run_command("/bind " + secret, inbound, replace(self.services, binding_handler=binding))
        self.assertEqual(result.status, "unavailable")
        self.assertNotIn(secret, result.text)
