"""VM proof and multipart files stay on their physical Discord endpoint."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import json
import unittest
from unittest.mock import AsyncMock

from src.discord_api.http import RestClient
from src.plugins.ai_chat.adapters.discord.files import FileUploader
from src.plugins.ai_chat.adapters.discord.outbox import DiscordOutbox
from src.plugins.ai_chat.adapters.discord.renderer import render_plan
from src.plugins.ai_chat.adapters.discord.sender import DiscordSender
from src.plugins.ai_chat.adapters.discord.vm import VMHTTP, system_input, vm_sessions
from src.plugins.ai_chat.background_tools import ContainerToolSession
from src.plugins.ai_chat.config import settings
from src.plugins.ai_chat.application.vm_api import VMWriteAdmission
from src.plugins.ai_chat.delivery import DeliveryStore
from src.plugins.ai_chat.delivery_types import OutboxInvariantError
from src.plugins.ai_chat.message_ir import MessageBody, TextNode
from src.plugins.ai_chat.platform_types import EndpointKey
from tests.fake_discord import BOT, FakeDiscord, message
from tests.test_discord_adapter_inbox import InboxFixture


class DiscordVMOutboxTests(InboxFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.uploader = FileUploader(Path(temporary.name))
        self.accept('MESSAGE_CREATE', message(mentions=[BOT]))
        self.endpoint = EndpointKey(self.account, 'group', 'TEST_GUILD/TEST_CHANNEL')
        self.deliveries = DeliveryStore(self.database, recover_interrupted=False)
        self.addCleanup(self.deliveries.close)
        self.outbox = DiscordOutbox(self.deliveries, admission=self.store.admitted)
        self.sessions = vm_sessions(self.store.transaction, self.token, private_admission=self.store.admitted)
        self.outbox.vm_sessions = self.sessions
        route = self.rows('SELECT generation,route_epoch FROM qq_official_endpoints')[0]
        self.source = self.sessions.issue(self.endpoint, 's123456', '00000000-0000-0000-0000-000000000001',
            expected_route=(route['generation'], route['route_epoch'])).source
        self.http = VMHTTP.__new__(VMHTTP)
        self.http.sessions = self.sessions
        self.http.runtime = SimpleNamespace(outbox=self.outbox)
        self.http.lifecycle = SimpleNamespace(api=SimpleNamespace(actions=VMWriteAdmission(self.sessions)))

    async def calls(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    async def current(self):
        with self.store.transaction() as cursor:
            self.store.epoch_guard(cursor, self.token)

    async def test_real_vm_tool_session_wakes_as_unprivileged_system_member(self):
        inbound, actor = system_input(self.identity, self.endpoint, '', int(self.store.clock()), native_message_id='container')
        self.assertEqual((actor.identity_kind, actor.native_user_id, inbound.platform_role), ('group_member', 'container', 'member'))
        self.assertFalse(self.identity.host_owner(actor))
        self.assertTrue(self.identity.admitted(self.endpoint, actor))
        scope = SimpleNamespace(identity=SimpleNamespace(endpoint=self.endpoint), current=AsyncMock())
        units = SimpleNamespace(wake=AsyncMock(return_value={'ok': True, 'accepted': True}))
        app = SimpleNamespace(settings=settings, message_ledger=None, conversations=None)
        session = ContainerToolSession(app, scope, self.http, inbound=inbound, units_handler=units)
        result = json.loads(await session.execute_tool('units_wake', {'text': 'TEST_WAKE'}))
        self.assertTrue(result['accepted'])
        units.wake.assert_awaited_once_with(scope, 'TEST_WAKE', unit='')

    async def test_vm_say_uses_proof_and_revocation_is_checked_at_send(self):
        actor = self.rows('SELECT bot_native_id FROM qq_official_accounts')[0]
        self.assertEqual(actor['bot_native_id'], 'TEST_BOT')
        from src.plugins.ai_chat.platform_delivery.identity_store import snapshot
        with self.store.transaction() as cursor:
            bot = snapshot(cursor, self.account).bot_actor
        with self.assertRaisesRegex(OutboxInvariantError, 'vm_source_unavailable'):
            self.outbox.enqueue(self.token, rendered=render_plan(MessageBody((TextNode(0, 'TEST'),)), self.endpoint),
                requester=bot, logical_key='TEST_FORGED', source_scope_key=self.endpoint.scope.key,
                expires_at=int(self.store.clock()) + 300)
        plan, delivery = self.http._enqueue_say(self.source, generation=0, request_id='TEST_VM', text='TEST_VM_TEXT')
        self.assertEqual(self.http._enqueue_say(self.source, generation=0, request_id='TEST_VM', text='TEST_VM_TEXT'), (plan, delivery))
        self.sessions.discard(self.source)
        async with FakeDiscord() as fake:
            rest = RestClient(fake.token, base_url=fake.base_url)
            self.addAsyncCleanup(rest.aclose)
            sender = DiscordSender(self.account, self.token, self.outbox, self.ledger, rest=rest,
                database_calls=self.calls, ensure_current=self.current)
            self.addAsyncCleanup(sender.stop)
            result = await sender.send_delivery(delivery)
            self.assertEqual(result.status, 'failed')
            self.assertEqual(fake.requests, [])

    async def test_revocation_while_loading_file_never_reaches_rest(self):
        content = b'TEST_ATTACHMENT'
        uploaded = await self.uploader.upload(self.endpoint, content, 'TEST_FILE.txt')
        _, delivery = self.http._enqueue_file(self.source, generation=0, request_id='TEST_REVOKE_REQUEST',
            path='/work/TEST_FILE.txt', filename='TEST_FILE.txt', content=content, uploaded=uploaded)
        read_uploaded = self.uploader.read_uploaded
        def revoke_during_read(endpoint, descriptor):
            upload = read_uploaded(endpoint, descriptor)
            self.sessions.discard(self.source)
            return upload
        self.uploader.read_uploaded = revoke_during_read
        async with FakeDiscord() as fake:
            rest = RestClient(fake.token, base_url=fake.base_url)
            self.addAsyncCleanup(rest.aclose)
            sender = DiscordSender(self.account, self.token, self.outbox, self.ledger, rest=rest,
                uploader=self.uploader, database_calls=self.calls, ensure_current=self.current)
            self.addAsyncCleanup(sender.stop)
            result = await sender.send_delivery(delivery)
            self.assertEqual(result.status, 'failed')
            self.assertEqual(self.rows('SELECT state,acceptance FROM delivery_attempts'),
                             [{'state': 'confirmed_unaccepted', 'acceptance': 'confirmed_no'}])
            self.assertEqual(fake.requests, [])

    async def test_vm_multipart_records_native_receipt_and_canonical_file(self):
        content = b'TEST_ATTACHMENT'
        uploaded = await self.uploader.upload(self.endpoint, content, 'TEST_FILE.txt')
        _, delivery = self.http._enqueue_file(self.source, generation=0, request_id='TEST_FILE_REQUEST',
            path='/work/TEST_FILE.txt', filename='TEST_FILE.txt', content=content, uploaded=uploaded)
        async with FakeDiscord() as fake:
            rest = RestClient(fake.token, base_url=fake.base_url)
            self.addAsyncCleanup(rest.aclose)
            sender = DiscordSender(self.account, self.token, self.outbox, self.ledger, rest=rest,
                uploader=self.uploader, database_calls=self.calls, ensure_current=self.current)
            self.addAsyncCleanup(sender.stop)
            self.assertEqual((await sender.send_delivery(delivery)).status, 'committed')
            self.assertEqual(fake.requests[0]['path'], '/channels/TEST_CHANNEL/messages')
            self.assertEqual(fake.requests[0]['files']['files[0]'][2], content)
            self.assertEqual(len(self.rows("SELECT * FROM messages WHERE direction='outbound'")), 1)
            self.assertEqual(self.rows('SELECT send_mode FROM delivery_attempts'), [{'send_mode': 'native'}])
