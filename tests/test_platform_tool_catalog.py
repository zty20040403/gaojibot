"""Model-facing catalogs built by real account-bound sessions, with local ports only."""
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from jsonschema import Draft202012Validator

from src.plugins.ai_chat.adapters.discord.authority import DiscordIdentity
from src.plugins.ai_chat.adapters.discord.files import FileServices as DiscordFiles
from src.plugins.ai_chat.adapters.discord.media import DiscordMedia
from src.plugins.ai_chat.adapters.discord.turn_platform import DiscordTurnPlatform
from src.plugins.ai_chat.adapters.discord.vm import vm_lifecycle as discord_vm_lifecycle
from src.plugins.ai_chat.adapters.qq_official.file_services import FileServiceConfig, FileServices as QQFiles
from src.plugins.ai_chat.adapters.qq_official.media_runtime import MediaConfig, OfficialMediaService
from src.plugins.ai_chat.adapters.qq_official.turn_platform import OfficialTurnPlatform
from src.plugins.ai_chat.adapters.qq_official.vm_factory import vm_lifecycle as qq_vm_lifecycle
from src.plugins.ai_chat.application.accounts import AccountServices
from src.plugins.ai_chat.application.background_agents import BackgroundAgents
from src.plugins.ai_chat.application.platform_chat import PlatformChatService
from src.plugins.ai_chat.config import settings
from src.plugins.ai_chat.job_gateway import JobGateway
from src.plugins.ai_chat.message_ir import MessageBody, TextNode
from src.plugins.ai_chat.model_catalog import ModelCapabilities, ModelProfile
from src.plugins.ai_chat.platform_delivery.executions import ExecutionBinding, ExecutionHandle
from src.plugins.ai_chat.platform_types import AccountKey, ActorKey, EndpointKey, InboundMessage
from src.plugins.ai_chat.tool_policy import configure_tool_overrides


# Discord has its own view_image/read_attachment/import_file_to_sandbox definitions;
# these names are shared capabilities, not the QQ media implementations.
QQ_EXCLUSIVE = {
    'voice_call', 'recall_message', 'view_forward', 'send_forward_summary',
    'transcribe_voice', 'reply_with_voice', 'send_sticker', 'find_stickers',
    'bind_owner', 'owner_binding', 'bind_group', 'bind_group_owner',
}

# Full ordered definitions from this tree before any split-10 tool changes.
# Hashes include descriptions, parameter schemas, ordering and extra fields.
QQ_FOREGROUND_SHA256 = {
    'private': '850a714f10b4425935bf097965847ba6ba00a4716eb35c4d7fafa80e23f71164',
    'group': '4c1023fade65219abe6ef9d1399b1aef81bb261295dff1ed286d126ab207bc0b',
}
QQ_BACKGROUND_SHA256 = 'e9475c58f2eae82b71bf594c31fbe5cfd66bc0d98f35ce1fad2746fe9756d1c1'
QQ_CONTAINER_SHA256 = '57568632e1933574116df5060998354b8f2c16c42c1b8afcd99874d95586412f'
DISCORD_FOREGROUND_SHA256 = '560f546baa8236a792000751c036139086c1fb2faf9b6d74f7c408c1ccfb48e8'


class Cursor:
    def execute(self, *_args):
        return self

    def fetchone(self):
        return None


@contextmanager
def transaction():
    yield Cursor()


async def call(function, *args, **kwargs):
    return function(*args, **kwargs)


class SandboxManager:
    max_file_bytes = 10 * 1024 * 1024

    async def export_artifact(self, owner, sandbox_id, path, *, file_only, max_bytes):
        raise AssertionError('schema test must not execute a sandbox')


def inbound_for(platform, kind):
    account = AccountKey(platform, 'TEST_APP_' + platform, 'test')
    native = ('TEST_MEMBER' if platform == 'qq-official' else 'TEST_DM') if kind == 'private' else (
        'TEST_GROUP' if platform == 'qq-official' else 'TEST_GUILD/TEST_CHANNEL')
    endpoint = EndpointKey(account, kind, native)
    actor = (ActorKey(account, 'c2c_user', '', native) if platform == 'qq-official' and kind == 'private'
             else ActorKey(account, 'group_member', native, 'TEST_MEMBER') if platform == 'qq-official'
             else ActorKey(account, 'user', '', 'TEST_OWNER'))
    return InboundMessage(endpoint, actor, None, 'TEST_MESSAGE', 'TEST_USER', 'member',
                          MessageBody((TextNode(0, 'TEST_TEXT'),)), True, None, 100, None)


def digest(tools):
    encoded = json.dumps(tools, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
    return hashlib.sha256(encoded).hexdigest()


def by_name(tools):
    return {item['function']['name']: item for item in tools}


def model_response(kwargs):
    message = SimpleNamespace(content='TEST_RESPONSE', tool_calls=[])
    if kwargs.get('stream'):
        async def stream():
            yield SimpleNamespace(choices=[SimpleNamespace(delta=message, finish_reason='stop')])
        return stream()
    return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)


class Split10ToolCatalogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        configure_tool_overrides({})
        self.addCleanup(configure_tool_overrides, {})
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.profile = ModelProfile(
            name='TEST_MODEL', provider='test', protocol='openai-chat', model='TEST_MODEL',
            base_url='https://example.invalid', api_key_required=False,
            capabilities=ModelCapabilities(vision=True),
        )
        self.app = SimpleNamespace(
            settings=replace(settings, search_enabled=True, search_auto_enabled=True,
                voice_app_id='TEST_VOICE_APP', voice_access_key='TEST_VOICE_KEY',
                admin_origin='https://example.invalid', video_profile='TEST_VIDEO',
                media_max_vision_bytes=20 * 1024 * 1024, max_input_chars=1500,
                sandbox_operations_owners=frozenset()),
            db_call=call, logger=logging.getLogger(__name__), conversations=None,
            message_ledger=SimpleNamespace(get_in_scope=lambda *_: None), media_library=object(),
            sandbox_manager=SandboxManager(), state_dir=Path(self.tmp.name), usage_store=None,
            vision_worker=None, skill_registry=SimpleNamespace(prompt_index=lambda: ''),
            model_preferences=SimpleNamespace(get_explicit=lambda _: None, get_scope_default=lambda _: None),
            reasoning_preferences=SimpleNamespace(get_explicit=lambda _: None, get_scope_member_default=lambda _: None),
            job_gateway=SimpleNamespace(port=1234),
        )
        self.row = {'state': 'executing', 'deadline_at': 1000, 'canonical_message_id': 3,
                    'journal_turn_id': None, 'execution_kind': 'chat'}
        self.enterContext(patch('src.plugins.ai_chat.platform_delivery.executions.assert_execution_current',
                                return_value=self.row))
        self.enterContext(patch('src.plugins.ai_chat.application.file_services.assert_epoch'))
        self.enterContext(patch('socket.socket.connect', side_effect=AssertionError('network forbidden')))
        self.enterContext(patch('socket.socket.connect_ex', side_effect=AssertionError('network forbidden')))

    async def foreground(self, platform_name, kind, *, qq_media=None):
        inbound = inbound_for(platform_name, kind)
        account = inbound.endpoint.account
        token = SimpleNamespace(account_key=account.key)
        handle = ExecutionHandle('TEST_EXEC', 'TEST_INBOX', inbound.endpoint, inbound.actor, 3,
            inbound.native_message_id, inbound.scope.key, 1, 0, 1, 1, 1, 1000, 'final', 'chat')
        binding = ExecutionBinding(token, handle, lambda *_: True)
        outbox = SimpleNamespace(deliveries=SimpleNamespace(transaction=transaction))
        store = SimpleNamespace(clock=lambda: 100, admitted=lambda *_: True, transaction=transaction)
        runtime = SimpleNamespace(_token=token, _stopping=False, _calls=call, store=store,
            deliveries=outbox.deliveries, services=AccountServices(), cache=object())
        if platform_name == 'qq-official':
            files = QQFiles(runtime, token, object(), FileServiceConfig(
                private_directory=Path(self.tmp.name), manager=self.app.sandbox_manager, generation_enabled=True))
            self.addAsyncCleanup(files.close)
            media = OfficialMediaService(runtime, token, self.app, qq_media or
                MediaConfig(ocr=True, asr=True, documents=True, forwards=True, stickers=True))
            platform = OfficialTurnPlatform(inbound, execution=binding, outbox=outbox,
                database_calls=call, transport_state=lambda: None, clock=lambda: 100)
        else:
            files = DiscordFiles(runtime, token, self.app)
            self.addAsyncCleanup(files.close)
            media = DiscordMedia(runtime, token, self.app)
            platform = DiscordTurnPlatform(inbound, execution=binding, outbox=outbox,
                database_calls=call, transport_state=lambda: None, clock=lambda: 100)
        runtime.services.file_service = files
        runtime.services.agent_service = SimpleNamespace(control=AsyncMock(return_value={'jobs': []}))
        platform.application_services = runtime.services
        service = PlatformChatService(self.app, scope_enabled=lambda _: True,
            media_factory=media.foreground, generation_factory=files.generation.foreground)
        requests = []
        async def completion(**kwargs):
            requests.append(deepcopy(kwargs))
            return model_response(kwargs)
        with patch('src.plugins.ai_chat.agent_loop._create_completion', new=completion):
            answer = await service.ask(inbound, platform, 'TEST_TEXT', selected_profile_override=self.profile)
        self.assertEqual(answer, 'TEST_RESPONSE')
        self.assertEqual(len(requests), 1)
        return requests[0]['tools']

    async def background(self, platform_name, kind):
        inbound = inbound_for(platform_name, kind)
        token = SimpleNamespace(account_key=inbound.endpoint.account.key)
        store = SimpleNamespace(clock=lambda: 100, transaction=transaction, admitted=lambda *_: True)
        runtime = SimpleNamespace(_calls=call, store=store, jobs=SimpleNamespace(_transaction=transaction))
        agents = BackgroundAgents(runtime, token, self.app, source_role=None, host_owner=None,
            vm_factory=None, render=None, notes='', wake_source=None)
        # Storage is local fake data; the real BackgroundAgents.session builds and augments the session.
        agents.restore = lambda row: inbound
        if kind == 'group':
            agents.host_owner = lambda *_: False
            agents.check = lambda *_: None
            row = {'account_key': token.account_key, 'endpoint_key': inbound.endpoint.key,
                   'actor_key': inbound.actor.key, 'scope_key': inbound.scope.key,
                   'canonical_message_id': 3, 'native_message_id': inbound.native_message_id,
                   'conversation_generation': 0, 'endpoint_generation': 1, 'route_epoch': 0}
            live = {**row, 'status': 'running', 'state': 'running', 'lease_owner': 'TEST_LEASE',
                    'lease_generation': 1, 'lease_until': 1000, 'deadline_at': 1000}
            class LiveCursor(Cursor):
                def fetchone(self):
                    return live
            @contextmanager
            def live_transaction():
                yield LiveCursor()
            store.transaction = live_transaction
        else:
            row = {}
        job = SimpleNamespace(job_id=3, lease_owner='TEST_LEASE', lease_generation=1)
        return await agents.session(row, job, AsyncMock())

    def container(self, platform_name, kind):
        inbound = inbound_for(platform_name, kind)
        token = SimpleNamespace(account_key=inbound.endpoint.account.key)
        store = SimpleNamespace()
        runtime = SimpleNamespace(store=store)
        factory = qq_vm_lifecycle
        if platform_name == 'discord':
            identity = DiscordIdentity(inbound.endpoint.account, ('TEST_OWNER',), 'TEST_BOT')
            if kind == 'private':
                identity.restore_private(inbound.endpoint, inbound.actor)
            store.identity = identity
            factory = discord_vm_lifecycle
        lifecycle = factory(transaction=transaction, lease=token, private_admission=lambda *_: True,
            manager=self.app.sandbox_manager, calls=call, gateway=self.app.job_gateway,
            logger=self.app.logger, clock=lambda: 100, runtime=runtime, app=self.app)
        scope = SimpleNamespace(identity=SimpleNamespace(endpoint=inbound.endpoint), current=AsyncMock())
        session = lifecycle.tool_session(scope)
        if platform_name == 'discord':
            actor = session.turn.context.inbound.actor
            self.assertEqual(actor.native_user_id, 'TEST_OWNER' if kind == 'private' else 'container')
        return session

    async def gateway_tools(self, session):
        gateway = JobGateway(port=1234, upstream=lambda: None, model=lambda: None, logger=self.app.logger)
        self.addAsyncCleanup(gateway.close)
        channel = SimpleNamespace(session=session, current=AsyncMock())
        response = await gateway._job_tools(SimpleNamespace(state=SimpleNamespace(channel=channel)))
        self.assertEqual(response.status_code, 200)
        channel.current.assert_awaited_once()
        return json.loads(response.body)['tools']

    def assert_catalog(self, tools):
        names = [item['function']['name'] for item in tools]
        self.assertEqual(len(names), len(set(names)))
        for item in tools:
            self.assertEqual(item['type'], 'function')
            function = item['function']
            self.assertTrue(function['name'])
            self.assertTrue(function['description'])
            Draft202012Validator.check_schema(function['parameters'])

    async def test_foreground_model_request_uses_account_media_and_qq_only_gates(self):
        catalogs = {}
        for platform in ('qq-official', 'discord'):
            for kind in ('private', 'group'):
                with self.subTest(platform=platform, kind=kind):
                    tools = await self.foreground(platform, kind)
                    self.assert_catalog(tools)
                    catalogs[(platform, kind)] = by_name(tools)
                    expected = QQ_FOREGROUND_SHA256[kind] if platform == 'qq-official' else DISCORD_FOREGROUND_SHA256
                    self.assertEqual(digest(tools), expected)
                    if platform == 'discord':
                        self.assertNotIn('qq', json.dumps(tools, ensure_ascii=False).lower())
                        self.assertNotIn('openid', json.dumps(tools, ensure_ascii=False).lower())
        for kind in ('private', 'group'):
            qq, discord = catalogs[('qq-official', kind)], catalogs[('discord', kind)]
            self.assertFalse(QQ_EXCLUSIVE & discord.keys())
            self.assertTrue({'view_forward', 'send_forward_summary', 'transcribe_voice',
                             'reply_with_voice', 'send_sticker', 'find_stickers', 'recall_message'} <= qq.keys())
            self.assertEqual('voice_call' in qq, kind == 'private')
            if kind == 'private':
                self.assertEqual(qq['voice_call']['function']['parameters'],
                                 {'type': 'object', 'properties': {}, 'additionalProperties': False})
            self.assertEqual(qq['reply_with_voice']['function']['parameters'], {
                'type': 'object', 'properties': {'text': {'type': 'string', 'minLength': 1}},
                'required': ['text'], 'additionalProperties': False,
            })
            self.assertEqual(qq['recall_message']['function']['parameters']['required'], ['id'])
            self.assertTrue({'view_image', 'read_attachment', 'import_file_to_sandbox', 'shell',
                             'run_code', 'agent', 'say', 'web_search'} <= discord.keys())
            for name in ('view_image', 'read_attachment', 'import_file_to_sandbox'):
                self.assertNotEqual(qq[name], discord[name])
                self.assertIn('缓存', discord[name]['function']['description'])
            for name in {'shell', 'run_code', 'agent', 'say', 'web_search', 'history'}:
                self.assertEqual(qq[name], discord[name])

    async def test_background_and_container_session_catalogs_are_platform_neutral(self):
        catalogs = {}
        for platform in ('qq-official', 'discord'):
            for kind in ('private', 'group'):
                with self.subTest(platform=platform, kind=kind):
                    background = await self.background(platform, kind)
                    container = self.container(platform, kind)
                    for mode, session in (('background', background), ('container', container)):
                        tools = session.tools
                        self.assert_catalog(tools)
                        self.assertFalse(QQ_EXCLUSIVE & by_name(tools).keys())
                        if platform == 'discord':
                            self.assertNotIn('qq', json.dumps(tools, ensure_ascii=False).lower())
                            self.assertNotIn('openid', json.dumps(tools, ensure_ascii=False).lower())
                        # This is the payload consumed by sandbox_pi_tools.ts, not a hand-built catalog.
                        payload = await self.gateway_tools(session)
                        self.assertEqual(payload, [item['function'] for item in tools])
                        catalogs[(platform, kind, mode)] = tools
                        if platform == 'qq-official':
                            self.assertEqual(digest(tools), QQ_BACKGROUND_SHA256 if mode == 'background'
                                             else QQ_CONTAINER_SHA256)
        for kind in ('private', 'group'):
            self.assertEqual(catalogs[('qq-official', kind, 'background')], catalogs[('discord', kind, 'background')])
            self.assertEqual(catalogs[('qq-official', kind, 'container')],
                             catalogs[('discord', kind, 'container')])
            bg = by_name(catalogs[('qq-official', kind, 'background')])
            vm = by_name(catalogs[('qq-official', kind, 'container')])
            self.assertTrue({'history', 'web_search', 'web_fetch', 'use_skill', 'github', 'send_file',
                             'send_image', 'action_status', 'record_video_summary', 'analyze_video'} <= bg.keys())
            self.assertTrue({'history', 'web_search', 'web_fetch', 'use_skill', 'github', 'say', 'send_file',
                             'send_image', 'action_status', 'agent_ask', 'units_keepalive', 'units_wake'} <= vm.keys())
            for name in ('send_file', 'send_image'):
                self.assertIn('request_id', bg[name]['function']['parameters']['required'])
                self.assertNotIn('request_id', vm[name]['function']['parameters']['required'])

    async def test_configured_capability_gates_do_not_leak_tools(self):
        self.app.settings = replace(self.app.settings, search_enabled=False, search_auto_enabled=False,
                                    voice_app_id='', video_profile='')
        for platform in ('qq-official', 'discord'):
            with self.subTest(platform=platform):
                foreground = by_name(await self.foreground(platform, 'private', qq_media=MediaConfig()))
                background = by_name((await self.background(platform, 'private')).tools)
                container = by_name(self.container(platform, 'private').tools)
                for catalog in (foreground, background, container):
                    self.assertFalse({'web_search', 'web_fetch', 'voice_call'} & catalog.keys())
                self.assertNotIn('analyze_video', background)
                self.assertIn('record_video_summary', background)
                if platform == 'qq-official':
                    self.assertFalse({'view_forward', 'send_forward_summary', 'transcribe_voice',
                                      'read_attachment', 'view_image', 'send_sticker'} & foreground.keys())
                    # File delivery and sandbox remain available independently of media read flags.
                    self.assertTrue({'reply_with_voice', 'import_file_to_sandbox', 'shell'} <= foreground.keys())
                else:
                    self.assertFalse(QQ_EXCLUSIVE & foreground.keys())
                    self.assertTrue({'view_image', 'read_attachment', 'import_file_to_sandbox'} <= foreground.keys())
