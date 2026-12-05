"""Actual gateway, shared model/tool loop, durable jobs and M3 fake transport."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests import test_qq_official_runtime as runtime_fixture
from tests.test_qq_official_runtime_sender import verified_ready_platform
from src.bot_storage import DatabaseCalls
from src.plugins.ai_chat.config import settings
from src.plugins.ai_chat.conversation_window import ConversationStore
from src.plugins.ai_chat.ledger import MessageLedger
from src.plugins.ai_chat.model_catalog import ModelCatalog
from src.plugins.ai_chat.model_preferences import ModelPreferenceStore
from src.plugins.ai_chat.platform_types import EndpointKey
from src.plugins.ai_chat.quota import UsageStore
from src.plugins.ai_chat.skills import SkillRegistry
from src.plugins.ai_chat.tasks import RunningTaskRegistry
from src.plugins.ai_chat.turn_journal import TurnJournal
from tests.shared_gateway_fixture import fake_gateway


def model_response(content, tool_calls, kwargs):
    message=SimpleNamespace(content=content,tool_calls=tool_calls)
    if kwargs.get('stream'):
        async def stream():
            yield SimpleNamespace(choices=[SimpleNamespace(delta=message,finish_reason='stop')])
        return stream()
    return SimpleNamespace(choices=[SimpleNamespace(message=message)],usage=None)


class OfficialTurnFixture:
    setUp = runtime_fixture.OfficialRuntimeTests.setUp
    runtime = runtime_fixture.OfficialRuntimeTests.runtime
    query = runtime_fixture.OfficialRuntimeTests.query
    wait_db = runtime_fixture.OfficialRuntimeTests.wait_db

    def application(self):
        from tests.test_job_gateway import free_port
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        ledger, journal = MessageLedger(self.database), TurnJournal(self.database)
        projection, usage = ConversationStore(self.database), UsageStore(self.database)
        for store in (ledger, journal, projection, usage):
            self.addCleanup(store.close)
        calls = DatabaseCalls()
        self.addAsyncCleanup(calls.close)
        app = SimpleNamespace(
            settings=replace(settings, search_enabled=False,background_gateway_port=free_port()), db_call=calls,
            logger=self.logger, model_preferences=ModelPreferenceStore(None),
            reasoning_preferences=ModelPreferenceStore(None), running_tasks=RunningTaskRegistry(),
            model_catalog=ModelCatalog.from_json(json.dumps({"default": "test", "profiles": {
                "test": {"provider": "openai", "model": "TEST_MODEL", "api_key_required": False},
                "other": {"provider": "openai", "model": "TEST_OTHER_MODEL", "api_key_required": False},
            }}), default_profile="test", environ={}),
            message_ledger=ledger, turn_journal=journal, conversations=projection, usage_store=usage,
            skill_registry=SkillRegistry(Path(temporary.name) / "skills"),
        )
        fake_gateway(app)
        return app

    async def open_runtime(self, fake, app):
        fake.app_id = "TEST_COMPOSED_" + self._testMethodName
        runtime = self.runtime(loaded=runtime_fixture.loaded_config(fake.app_id, base=fake.base_url),
            application=app, ledger=app.message_ledger, journal=app.turn_journal)
        self.assertTrue(await runtime.start())
        await asyncio.wait_for(fake.wait_ready(), 5)
        await self.wait_db("SELECT bot_native_id FROM qq_official_accounts WHERE bot_identity_source='ready'")
        self.assertTrue(runtime.status()["turn_execution_connected"])
        return runtime

    async def emit(self, fake, *, native, content, group=False):
        if not group:
            fake.proactive_allowed[('user', 'TEST_RUNTIME_OWNER')] = True
        data = {"id": native, "content": content,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "author": {"member_openid" if group else "user_openid": "TEST_MEMBER" if group else "TEST_RUNTIME_OWNER"},
                "message_scene": {"ext": {"msg_idx": "TEST_INDEX_" + native}}}
        if group:
            data.update(group_openid="TEST_GROUP", mentions=[{
                "member_openid": "TEST_BOT_MENTION", "is_you": True, "bot": True, "nickname": "TEST bot"}])
        await fake.emit("GROUP_AT_MESSAGE_CREATE" if group else "C2C_MESSAGE_CREATE", data)

    async def complete(self, native, *, timeout=5):
        return await self.wait_db("""SELECT x.execution_id,x.state,x.journal_turn_id,x.plan_id,d.status
            FROM qq_official_inbound_events i JOIN qq_official_turn_executions x ON x.inbox_id=i.inbox_id
            JOIN deliveries d ON d.plan_id=x.plan_id
            WHERE i.native_message_id=? AND d.status='committed'""", (native,), timeout=timeout)


class OfficialTurnEndToEndTests(OfficialTurnFixture, unittest.IsolatedAsyncioTestCase):
    async def test_first_requests_keep_tail_message_prefix_and_clear_resets_it(self):
        from src.plugins.ai_chat.message_ir import MessageBody, TextNode
        from src.plugins.ai_chat.platform_types import ActorKey

        requests = []

        async def completion(**kwargs):
            requests.append(kwargs['messages'])
            return model_response('TEST cache answer', [], kwargs)

        with patch('src.plugins.ai_chat.agent_loop._create_completion', new=completion):
            async with verified_ready_platform() as fake:
                app = self.application()
                runtime = await self.open_runtime(fake, app)
                endpoint = EndpointKey(runtime.loaded.account, 'private', 'TEST_RUNTIME_OWNER')
                actor = ActorKey(runtime.loaded.account, 'c2c_user', '', 'TEST_RUNTIME_OWNER')

                def chatter(text):
                    app.message_ledger.record_message(
                        endpoint.scope, native_message_id=text, sender_native_user_id=actor.native_user_id,
                        sender_display='TEST_MEMBER', body=MessageBody((TextNode(0, text),)),
                        occurred_at=int(datetime.now(timezone.utc).timestamp()), actor=actor, source_endpoint=endpoint,
                    )

                chatter('TEST seed history')
                await self.emit(fake, native='TEST_CACHE_FIRST', content='TEST first question')
                await self.complete('TEST_CACHE_FIRST')
                chatter('TEST between turns')
                await self.emit(fake, native='TEST_CACHE_SECOND', content='TEST second question')
                await self.complete('TEST_CACHE_SECOND')
                self.assertEqual(len(requests), 2)
                self.assertEqual(requests[1][:-3], requests[0][:-1])
                self.assertIn('（主人）：TEST first question', requests[0][-1]['content'])
                self.assertIn('TEST between turns', requests[1][-3]['content'])
                await self.emit(fake, native='TEST_CACHE_CLEAR', content='/clear')
                await self.complete('TEST_CACHE_CLEAR')
                chatter('TEST after clear')
                await self.emit(fake, native='TEST_CACHE_THIRD', content='TEST third question')
                await self.complete('TEST_CACHE_THIRD')
                self.assertEqual(len(requests), 3)
                self.assertIn('TEST after clear', requests[2][1]['content'])
                self.assertNotIn('TEST seed history', str(requests[2]))
                await runtime.stop()

    async def test_lost_scope_lease_resumes_and_sends_one_reply(self):
        started = asyncio.Event()

        async def completion(**kwargs):
            if not started.is_set():
                started.set()
                await asyncio.Event().wait()
            return model_response('TEST recovered reply', [], kwargs)

        with patch('src.plugins.ai_chat.agent_loop._create_completion', side_effect=completion) as model:
            async with verified_ready_platform() as fake:
                runtime = await self.open_runtime(fake, self.application())
                await self.emit(fake, native='TEST_SCOPE_RETRY', content='TEST question')
                await asyncio.wait_for(started.wait(), 5)
                with runtime.store.transaction() as cursor:
                    cursor.execute('UPDATE scope_leases SET expires_at=0')
                await self.complete('TEST_SCOPE_RETRY', timeout=12)
                self.assertEqual(model.await_count, 2)
                self.assertEqual([part['payload']['markdown']['content'] for part in fake.received], ['TEST recovered reply'])
                self.assertEqual(self.query('SELECT status FROM agent_turns'), [{'status': 'succeeded'}])
                self.assertEqual(self.query('SELECT execution_revision FROM qq_official_turn_executions'), [{'execution_revision': 2}])
                await runtime.stop()

    async def test_committed_stream_fragment_gets_one_notice_not_another_answer(self):
        async def partial(inbound, platform, text, **kwargs):
            await platform.send_fragment('TEST partial answer', 0)
            await asyncio.Event().wait()

        with patch('src.plugins.ai_chat.application.platform_chat.PlatformChatService.ask', side_effect=partial) as ask:
            async with verified_ready_platform() as fake:
                runtime = await self.open_runtime(fake, self.application())
                await self.emit(fake, native='TEST_PARTIAL', content='TEST question')
                query = "SELECT delivery_id FROM deliveries WHERE status='committed'"
                await self.wait_db(query)
                with runtime.store.transaction() as cursor:
                    cursor.execute('UPDATE scope_leases SET expires_at=0')
                await self.wait_db(query, predicate=lambda rows: len(rows) == 2, timeout=12)
                self.assertEqual([r['payload']['markdown']['content'] for r in fake.received],
                                 ['TEST partial answer', '刚才那条没回上，麻烦再说一次'])
                ask.assert_awaited_once()
                await runtime.stop()

    async def test_turn_renews_while_all_shared_database_slots_are_busy(self):
        entered, finish = asyncio.Event(), asyncio.Event()

        async def completion(**kwargs):
            entered.set()
            await finish.wait()
            return model_response('TEST renewed', [], kwargs)

        with patch('src.plugins.ai_chat.agent_loop._create_completion', new=completion):
            async with verified_ready_platform() as fake:
                runtime = await self.open_runtime(fake, self.application())
                await self.emit(fake, native='TEST_RENEW', content='TEST slow queue')
                await asyncio.wait_for(entered.wait(), 5)
                ready, release = threading.Barrier(5), threading.Event()

                def slow_call():
                    ready.wait(timeout=5)
                    release.wait()

                blockers = asyncio.gather(*(runtime._calls(slow_call) for _ in range(4)))
                try:
                    await asyncio.to_thread(ready.wait, 5)
                    query = 'SELECT expires_at FROM scope_leases WHERE scope_key=?'
                    scope = EndpointKey(runtime.loaded.account, 'private', 'TEST_RUNTIME_OWNER').scope.key
                    expiry = self.query(query, (scope,))[0]['expires_at']
                    await self.wait_db(query, (scope,), lambda rows: rows[0]['expires_at'] > expiry, timeout=8)
                finally:
                    release.set()
                    finish.set()
                    await blockers
                self.assertEqual((await self.complete('TEST_RENEW'))[0]['state'], 'handed_off')
                await runtime.stop()

    async def test_mid_turn_messages_merge_into_running_turn_without_queueing(self):
        app=self.application()
        calls=[]
        first_entered = asyncio.Event()
        extra_sent = asyncio.Event()

        async def completion(**kwargs):
            calls.append(kwargs)
            if len(calls)==1:
                first_entered.set()
                await extra_sent.wait()
                # Yield so gateway ingest appends the two mid-turn messages into active_state.pending
                for _ in range(30):
                    endpoint = next(iter(runtime.active_conversation_turns.values()), None)
                    if endpoint is not None and len(endpoint.pending) >= 2:
                        break
                    await asyncio.sleep(0.02)
                return model_response('TEST first draft', [], kwargs)
            return model_response('TEST merged answer', [], kwargs)

        with patch('src.plugins.ai_chat.agent_loop._create_completion', new=completion):
            async with verified_ready_platform() as fake:
                runtime=await self.open_runtime(fake,app)
                await self.emit(fake,native='TEST_BATCH_UNBOUND',content='TEST setup',group=True)
                await self.wait_db("SELECT inbox_id FROM qq_official_inbound_events WHERE native_message_id='TEST_BATCH_UNBOUND'")
                endpoint=EndpointKey(runtime.loaded.account,'group','TEST_GROUP')
                with runtime.store.transaction() as cursor:
                    cursor.execute("UPDATE qq_official_endpoints SET binding_state='active' WHERE endpoint_key=?",(endpoint.key,))
                await self.emit(fake,native='TEST_BATCH_0',content='那个',group=True)
                await asyncio.wait_for(first_entered.wait(), 5)
                await self.emit(fake,native='TEST_BATCH_1',content='明天的会',group=True)
                await self.emit(fake,native='TEST_BATCH_2',content='改到几点了',group=True)
                extra_sent.set()
                await self.complete('TEST_BATCH_0')
                self.assertEqual(len(calls),2)
                messages=json.dumps(calls[1]['messages'],ensure_ascii=False)
                for text in ('那个','明天的会','改到几点了'):
                    self.assertIn(text,messages)
                self.assertNotIn('（主人）',json.dumps(calls[1]['messages'][1:],ensure_ascii=False))
                self.assertEqual(len(fake.received),1)
                self.assertEqual(len(self.query('SELECT * FROM qq_official_turn_executions')),1)
                await runtime.stop()

    async def test_proactive_debounces_and_limits_conversation_to_eight_per_hour(self):
        from src.plugins.ai_chat.adapters.qq_official.native_background_factory import background_factory, ProactiveConfiguration
        app=self.application()
        app.settings = replace(app.settings, system_prompt='', style_examples='')
        main_calls = []
        async def main_completion(**kwargs):
            main_calls.append(kwargs)
            return model_response('TEST main proactive answer', [], kwargs)
        verdicts = iter([{'action': 'silent', 'classification_reason': '群友之间的对话'}] +
                        [{'action': 'speak', 'reason': '在讨论算法问题', 'classification_reason': '可以提供具体帮助'}] * 8)
        with patch('src.plugins.ai_chat.application.shared_proactive.ask_deepseek_json',
                   side_effect=lambda *args, **kwargs: next(verdicts)) as model, \
                patch('src.plugins.ai_chat.agent_loop._create_completion', new=main_completion), \
                patch('src.plugins.ai_chat.platform_delivery.attention.HOT_LOOK_SECONDS',1):
            async with verified_ready_platform() as fake:
                runtime=self.runtime(loaded=runtime_fixture.loaded_config(fake.app_id,base=fake.base_url),
                    application=app,ledger=app.message_ledger,journal=app.turn_journal,
                    background_factory=background_factory(proactive_configuration=ProactiveConfiguration(enabled=True),proactive_profile='test'))
                self.assertTrue(await runtime.start())
                await asyncio.wait_for(fake.wait_ready(),5)
                await self.wait_db("SELECT bot_native_id FROM qq_official_accounts WHERE bot_identity_source='ready'")
                await self.emit(fake,native='TEST_PROACTIVE_SETUP',content='TEST setup',group=True)
                await self.wait_db("SELECT inbox_id FROM qq_official_inbound_events WHERE native_message_id='TEST_PROACTIVE_SETUP'")
                endpoint=EndpointKey(runtime.loaded.account,'group','TEST_GROUP')
                with runtime.store.transaction() as cursor:
                    cursor.execute("UPDATE qq_official_endpoints SET binding_state='active' WHERE endpoint_key=?",(endpoint.key,))
                fake.proactive_allowed[('group','TEST_GROUP')]=True
                await runtime.sender.refresh_bound_groups()
                async def emit(index):
                    await fake.emit('GROUP_MESSAGE_CREATE',{
                        'id':f'TEST_PASSIVE_{index}','content':f'TEST conversation topic {index}',
                        'timestamp':datetime.now(timezone.utc).isoformat(),
                        'group_openid':'TEST_GROUP','author':{'member_openid':'TEST_MEMBER'}})
                await emit('silent')
                await self.wait_db("SELECT inbox_id FROM qq_official_proactive_observations WHERE state='discarded' AND decision_reason='群友之间的对话'")
                self.assertEqual(main_calls, [])
                self.assertFalse(fake.received)
                for index in ('burst1','burst2','0'):
                    await emit(index)
                for index in range(8):
                    if index:await emit(index)
                    await self.wait_db("SELECT count(*) AS count FROM qq_official_proactive_observations WHERE state='queued'",
                        predicate=lambda rows:rows[0]['count']==index+1)
                await emit(8)
                await self.wait_db("SELECT inbox_id FROM qq_official_inbound_events WHERE native_message_id='TEST_PASSIVE_8'")
                await asyncio.sleep(.4)
                self.assertEqual(model.call_count,9)
                self.assertEqual(len(self.query("SELECT inbox_id FROM qq_official_proactive_observations WHERE state='queued' AND decision_reason='可以提供具体帮助'")),8)
                self.assertGreaterEqual(len(main_calls), 1)
                expected = (Path(__file__).parent / 'fixtures/qq_official/system_prompt.txt').read_text('utf-8')
                for request in main_calls:
                    self.assertEqual([m for m in request['messages'] if m['role'] == 'system'],
                                     [{'role': 'system', 'content': expected}])
                self.assertIn('[判定：在讨论算法问题]', json.dumps(main_calls[0]['messages'], ensure_ascii=False))
                await runtime.stop()

    async def test_proactive_hourly_limit_is_independent_per_group_and_zero_skips_scoring(self):
        from src.plugins.ai_chat.adapters.qq_official.native_background_factory import background_factory, ProactiveConfiguration
        from src.plugins.ai_chat.conversation_config import change
        app=self.application()
        async def main_completion(**kwargs):
            return model_response('TEST proactive answer',[],kwargs)
        with patch('src.plugins.ai_chat.application.shared_proactive.ask_deepseek_json',
                   return_value={'action':'speak','reason':'TEST reason'}) as classifier, \
                patch('src.plugins.ai_chat.agent_loop._create_completion',new=main_completion), \
                patch('src.plugins.ai_chat.platform_delivery.attention.HOT_LOOK_SECONDS',0):
            async with verified_ready_platform() as fake:
                runtime=self.runtime(loaded=runtime_fixture.loaded_config(fake.app_id,base=fake.base_url),
                    application=app,ledger=app.message_ledger,journal=app.turn_journal,
                    background_factory=background_factory(proactive_configuration=ProactiveConfiguration(enabled=True),proactive_profile='test'))
                self.assertTrue(await runtime.start())
                await asyncio.wait_for(fake.wait_ready(),5)
                await self.wait_db("SELECT bot_native_id FROM qq_official_accounts WHERE bot_identity_source='ready'")
                groups=['TEST_GROUP','TEST_GROUP_B']
                for group in groups:
                    await fake.emit('GROUP_AT_MESSAGE_CREATE',{
                        'id':'TEST_SETUP_'+group,'content':'TEST setup',
                        'timestamp':datetime.now(timezone.utc).isoformat(),
                        'group_openid':group,'author':{'member_openid':'TEST_MEMBER'},
                        'mentions':[{'member_openid':'TEST_BOT_MENTION','is_you':True,'bot':True}]})
                    await self.wait_db('SELECT inbox_id FROM qq_official_inbound_events WHERE native_message_id=?',('TEST_SETUP_'+group,))
                    ep=EndpointKey(runtime.loaded.account,'group',group)
                    with runtime.store.transaction() as cursor:
                        cursor.execute("UPDATE qq_official_endpoints SET binding_state='active' WHERE endpoint_key=?",(ep.key,))
                        change(cursor,ep,'proactive_hourly_limit',1,actor='TEST_ADMIN',now=int(runtime.store.clock()))
                    fake.proactive_allowed[('group',group)]=True
                await runtime.sender.refresh_bound_groups()
                async def topic(group,index):
                    native=f'TEST_TOPIC_{group}_{index}'
                    await fake.emit('GROUP_MESSAGE_CREATE',{
                        'id':native,'content':'TEST conversation topic',
                        'timestamp':datetime.now(timezone.utc).isoformat(),
                        'group_openid':group,'author':{'member_openid':'TEST_MEMBER'}})
                    return (await self.wait_db('SELECT inbox_id FROM qq_official_inbound_events WHERE native_message_id=? AND status=\'processed\'',(native,),timeout=20))[0]['inbox_id']
                first=await topic(groups[0],0)
                second=await topic(groups[1],0)
                for inbox in (first,second):
                    await self.wait_db("SELECT inbox_id FROM qq_official_proactive_observations WHERE inbox_id=? AND state='queued'",(inbox,),timeout=20)
                with runtime.store.transaction() as cursor:
                    change(cursor,EndpointKey(runtime.loaded.account,'group',groups[0]),
                           'proactive_hourly_limit',0,actor='TEST_ADMIN',now=int(runtime.store.clock()))
                for group in groups:
                    await topic(group,1)
                # Wait for ingest workers to attempt classification, not just event persistence.
                await asyncio.sleep(.4)
                self.assertEqual(classifier.call_count,2)
                self.assertEqual(len(self.query("SELECT inbox_id FROM qq_official_proactive_observations WHERE state='queued'")),2)
                await runtime.stop()

    async def test_actual_group_at_and_c2c_share_model_loop_and_commit_real_wire_receipts(self):
        app = self.application()
        model_calls = []

        async def completion(**kwargs):
            model_calls.append(kwargs)
            names = {tool["function"]["name"] for tool in kwargs["tools"]}
            self.assertFalse(names & {"get_group_member_list", "get_group_file_list", "send_group_forward_msg",
                                     "set_msg_emoji_like", "ocr_image", "get_record", "sandbox_exec"})
            self.assertNotIn("TEST_APP_SECRET", json.dumps(kwargs, default=str))
            return model_response("TEST shared final", [], kwargs)

        with patch("src.plugins.ai_chat.agent_loop._create_completion", new=completion):
            async with verified_ready_platform() as fake:
                runtime = await self.open_runtime(fake, app)
                await self.emit(fake, native="TEST_C2C_TURN", content="TEST question")
                first = (await self.complete("TEST_C2C_TURN"))[0]
                self.assertIsNotNone(first["journal_turn_id"])
                # Establish the synthetic group before installing its trusted
                # test binding. An ordinary incoming message cannot bind it.
                await self.emit(fake, native="TEST_UNBOUND", content="TEST ignored", group=True)
                await self.wait_db("SELECT inbox_id FROM qq_official_inbound_events WHERE native_message_id='TEST_UNBOUND'")
                endpoint = EndpointKey(runtime.loaded.account, "group", "TEST_GROUP")

                def bind_fixture():
                    with runtime.store.transaction() as cursor:
                        runtime.store.epoch_guard(cursor, runtime._token)
                        cursor.execute("UPDATE qq_official_endpoints SET binding_state='active' WHERE endpoint_key=?",
                                       (endpoint.key,))
                await runtime._calls(bind_fixture)
                from src.plugins.ai_chat.conversation_config import change
                with runtime.store.transaction() as cursor:
                    change(cursor,endpoint,'proactive_hourly_limit',0,actor='TEST_ADMIN',now=int(runtime.store.clock()))
                    change(cursor,endpoint,'proactive_quiet_utc','00:00-23:59',actor='TEST_ADMIN',now=int(runtime.store.clock()))
                await self.emit(fake, native="TEST_GROUP_TURN", content="<@!TEST_BOT_MENTION> TEST group question", group=True)
                await self.complete("TEST_GROUP_TURN")
                self.assertEqual(len(model_calls), 2)
                self.assertEqual(len(fake.received), 2)
                for received, expected in zip(fake.received, ("TEST_C2C_TURN", "TEST_GROUP_TURN")):
                    self.assertEqual(received['payload'].get('msg_id', expected), expected)
                    self.assertEqual(received['payload'].get('msg_seq',1),1)
                    self.assertEqual(received["payload"]["msg_type"], 2)
                    self.assertEqual(received["payload"]["markdown"]["content"], "TEST shared final")
                self.assertEqual(len(self.query("SELECT * FROM delivery_receipts WHERE applied_at IS NOT NULL")), 2)
                self.assertEqual(len(self.query("SELECT * FROM turn_send_links")), 2)
                self.assertEqual(app.running_tasks.list_all(), [])
                await runtime.stop()

    async def test_overlong_final_reply_is_sent_not_dropped(self):
        app = self.application()
        long_text = "\n\n".join(f"TEST paragraph {index} " + "长" * 1900 for index in range(6))

        async def completion(**kwargs):
            from src.plugins.ai_chat.agent_loop import REPLY_SUMMARY_PROMPT
            summary = REPLY_SUMMARY_PROMPT in json.dumps(kwargs["messages"], ensure_ascii=False)
            return model_response("TEST summary" if summary else long_text, [], kwargs)

        # In production the loop's catalog is the application's; the summary resolves the profile by name.
        with patch("src.plugins.ai_chat.agent_loop._create_completion", new=completion), \
                patch("src.plugins.ai_chat.agent_loop._model_catalog", app.model_catalog):
            async with verified_ready_platform() as fake:
                runtime = await self.open_runtime(fake, app)
                await self.emit(fake, native="TEST_LONG_TURN", content="TEST question")
                row = (await self.complete("TEST_LONG_TURN"))[0]
                self.assertEqual(row["state"], "handed_off")
                content = fake.received[0]["payload"]["markdown"]["content"]
                self.assertTrue(content.startswith("TEST summary\n"))
                self.assertIn("回答太长", content)
                await runtime.stop()

    async def test_command_uses_existing_router_and_never_calls_model(self):
        app = self.application()
        with patch("src.plugins.ai_chat.agent_loop._create_completion", side_effect=AssertionError("command called model")):
            async with verified_ready_platform() as fake:
                runtime = await self.open_runtime(fake, app)
                for ordinal, content in enumerate(("/help", "/model other", "/effort high", "/usage", "/task", "/shell id")):
                    native = f"TEST_COMMAND_{ordinal}"
                    await self.emit(fake, native=native, content=content)
                    await self.complete(native)
                self.assertEqual(self.query("SELECT * FROM agent_turns"), [])
                self.assertEqual(len(fake.received), 6)
                self.assertIn("暂不支持", fake.received[-1]["payload"]["markdown"]["content"])
                values = dict(app.model_preferences.items())
                self.assertEqual(list(values.values()), ["other"])
                self.assertEqual(list(dict(app.reasoning_preferences.items()).values()), ["high"])
                await runtime.stop()


    async def test_memory_markdown_is_literal_and_clear_keeps_stored_memory(self):
        app = self.application()
        memory = '# TEST_HEADING\n- TEST_ITEM\n\n```TEST_CODE```'
        with patch('src.plugins.ai_chat.agent_loop._create_completion', side_effect=AssertionError('command called model')):
            async with verified_ready_platform() as fake:
                runtime = await self.open_runtime(fake, app)
                endpoint = EndpointKey(runtime.loaded.account, 'private', 'TEST_RUNTIME_OWNER')
                await runtime._calls(app.conversations.write_memory, endpoint.scope.key, memory)
                await self.emit(fake, native='TEST_MEMORY_MARKDOWN', content='/memory')
                await self.complete('TEST_MEMORY_MARKDOWN')
                payload = fake.received[-1]['payload']
                self.assertEqual(payload['msg_type'], 2)
                self.assertEqual(payload['markdown']['content'],
                    '## 会话记忆\n\n>     # TEST_HEADING\n>     - TEST_ITEM\n>\n>     ```TEST_CODE```')
                await self.emit(fake, native='TEST_CLEAR_MARKDOWN', content='/clear')
                await self.complete('TEST_CLEAR_MARKDOWN')
                self.assertEqual(fake.received[-1]['payload']['markdown']['content'],
                    '上下文已清空。之前的聊天记录还在，需要时我会用 `history` 查。')
                self.assertEqual(app.conversations.memory(endpoint.scope.key), memory)
                self.assertEqual(self.query('SELECT * FROM agent_turns'), [])
                await runtime.stop()

    async def test_consumer_factory_failure_leaves_no_gateway_or_worker_task(self):
        app = self.application()
        async with verified_ready_platform() as fake:
            fake.app_id = "TEST_COMPOSED_FACTORY_FAILURE"
            runtime = self.runtime(loaded=runtime_fixture.loaded_config(fake.app_id, base=fake.base_url),
                application=app, ledger=app.message_ledger, journal=app.turn_journal,
                turn_consumer_factory=lambda *_: (_ for _ in ()).throw(RuntimeError("TEST factory")))
            await runtime.start()
            async with asyncio.timeout(5):
                while runtime.state != "paused":
                    await asyncio.sleep(0.01)
                await runtime._idle.wait()
            self.assertIsNone(runtime._gateway)
            self.assertIsNone(runtime.sender)
            self.assertFalse(runtime.status()["turn_execution_connected"])
            self.assertEqual(fake.identify_count, 0)
            self.assertEqual(fake.received, [])
            await runtime.stop()


if __name__ == "__main__":
    unittest.main()
