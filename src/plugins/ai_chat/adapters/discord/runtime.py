"""One account binding; protocol, jobs, execution and delivery loops are shared."""
import asyncio
from pathlib import Path
from types import SimpleNamespace

from src.bot_storage import DatabaseCalls
from src.discord_api.errors import DiscordAPIError
from src.discord_api.events import Dispatch, parse_dispatch
from src.discord_api.gateway import GatewayConnection
from src.discord_api.http import RestClient
from ...application.accounts import AccountServices
from ...application.attachment_cache import AttachmentCache
from ...conversation_keys import account_job_kind
from ...delivery import DeliveryStore
from ...media.types import MediaDenied
from ...platform_types import EndpointKey
from ...platform_delivery.lease import DedicatedAccountLease, LeaseLost
from ...storage.jobs import DurableJobStore
from ...workers.durable_jobs import DurableJobWorker, JobDeferred
from .authority import DiscordIdentity
from .background import background_agents
from .files import FileServices
from .inbox import DiscordInbox
from .media import DiscordMedia
from .outbox import DiscordOutbox
from .sender import DiscordSender
from .turns import DiscordTurns

READ_BACK_PAGES = 10


class DiscordRuntime:
    def __init__(self, config, database, *, application, logger, services=None, on_initialized=None,
                 rest_factory=RestClient, gateway_factory=GatewayConnection, cache_reader=None):
        self.config, self.database, self.application, self.logger = config, database, application, logger
        self.services, self.on_initialized = services or AccountServices(), on_initialized
        self.rest_factory, self.gateway_factory, self.cache_reader = rest_factory, gateway_factory, cache_reader
        self._calls, self._lease_calls = DatabaseCalls(), DatabaseCalls()
        self.loaded = self.rest = self.gateway = self.store = self.jobs = self.deliveries = None
        self._lease = self._token = self._task = self.sender = None
        self._turn_tasks = set()
        self._stopping, self.authenticated = False, False
        self.ready = asyncio.Event()

    def register_diagnostics(self, app, account):
        return None

    async def _ensure_current(self):
        if self._stopping or not await self._lease_calls(self._lease.probe):
            raise LeaseLost('Discord account lease unavailable')

    async def _refresh_guilds(self):
        identity = self.store.identity
        for guild in await self.rest.guilds():
            details = await self.rest.guild(guild.id)
            identity.update(Dispatch('GUILD_CREATE', 0, details, {'d': {}}))

    async def _restore_private_peers(self):
        peers = await self._calls(self.store.private_peers, self._token)
        for endpoint, actor in peers:
            self.store.identity.restore_private(endpoint, actor)

    async def _read_back(self):
        """A new session replays nothing: read what each stored chat was sent meanwhile."""
        for endpoint, after in await self._calls(self.store.latest_messages, self._token):
            guild, _, channel = endpoint.native_conversation_id.rpartition('/')
            members, read = {}, 0
            try:
                for _ in range(READ_BACK_PAGES):
                    page = sorted(await self.rest.channel_messages(channel, after=after),
                                  key=lambda item: (len(item['id']), item['id']))
                    for data in page:
                        if guild:
                            # REST names neither the server nor the author's member roles.
                            author = data['author']['id']
                            if author not in members:
                                members[author] = await self._member(guild, author)
                            data = {**data, 'guild_id': guild, 'member': members[author]}
                        event = parse_dispatch({'op': 0, 's': None, 't': 'MESSAGE_CREATE', 'd': data})
                        self.store.identity.update(event)
                        await self._calls(self.store.read_back, event, token=self._token)
                    read += len(page)
                    if len(page) < 100:
                        break
                    after = page[-1]['id']
                else:
                    self.logger.warning('Discord read-back left the rest of channel %s after %d messages', channel, read)
            except DiscordAPIError as error:
                self.logger.warning('Discord read-back skipped channel %s: %s', channel, error)

    async def _member(self, guild, user):
        try:
            return await self.rest.guild_member(guild, user)
        except DiscordAPIError as error:
            if error.status != 404:
                raise
            return None

    async def start(self):
        self.loaded = self.config.load()
        if self.loaded is None:
            return False
        try:
            self.rest = self.rest_factory(self.loaded.token)
            try:
                bot = await self.rest.current_user()
                if not bot.bot:
                    raise ValueError
            except Exception:
                raise RuntimeError('Discord token verification failed') from None
            identity = DiscordIdentity(self.loaded.account, self.loaded.owner_user_ids, bot.id)
            self.jobs = await self._calls(DurableJobStore, self.database)
            self.deliveries = await self._calls(DeliveryStore, self.database, recover_interrupted=False)
            self.ledger, self.journal = self.application.message_ledger, self.application.turn_journal
            self.cache = AttachmentCache(self.jobs, Path(self.application.state_dir) / 'discord-attachments',
                self._calls, reader=self.cache_reader)
            self.store = DiscordInbox(self.database, identity=identity, ledger=self.ledger,
                jobs=self.jobs, cache=self.cache)
            await self._calls(self.store.ensure_account, self.loaded.account)
            self._lease = DedicatedAccountLease(self.database.dsn, self.loaded.account, schema=self.database.schema)
            self._token = await self._lease_calls(self._lease.acquire)
            if self._token is None:
                raise RuntimeError('Discord account already leased')
            await self._calls(self.store.verify_author, self._token)
            await self._restore_private_peers()
            await self._refresh_guilds()
            self.outbox = DiscordOutbox(self.deliveries, admission=self.store.admitted)
            self.services.file_service = FileServices(self, self._token, self.application)
            self.sender = DiscordSender(self.loaded.account, self._token, self.outbox, self.ledger,
                rest=self.rest, uploader=self.services.file_service.uploader, journal=self.journal,
                database_calls=self._calls, ensure_current=self._ensure_current)
            self.services.host_owner = lambda inbound: identity.host_owner(inbound.actor)
            def group_login_allowed(inbound, canonical):
                with self.store.transaction() as cursor:
                    return (self.store.admitted(cursor, inbound.endpoint, inbound.actor)
                        and (identity.host_owner(inbound.actor) or self.store.source_role(cursor, inbound.endpoint,
                            inbound.actor, canonical, now=int(self.store.clock())) in {'owner', 'admin'}))
            self.services.group_login_allowed = group_login_allowed
            if self.on_initialized:
                self.on_initialized(self)
            self.services.media_service = DiscordMedia(self, self._token, self.application)
            self.services.agent_service = background_agents(self, self._token, self.application)
            await self._calls(self.services.agent_service.store.recover, self.loaded.account.key)
            await self.services.agent_service.start()
            if self.services.agent_service.vm_lifecycle is not None:
                self.outbox.vm_sessions = self.services.agent_service.vm_lifecycle.store
            self.agent_worker = DurableJobWorker(self.jobs, logger=self.logger, concurrency=3,
                per_scope_limit=3, database_calls=self._calls)
            self.agent_worker.register(account_job_kind('agent', self.loaded.account.key), self.services.agent_service.execute)
            self.consumer = DiscordTurns(self, self._token, self.application)
            worker = self.application.job_worker
            if worker is None:
                raise RuntimeError('Discord requires the shared durable application worker')
            entry = self.application.accounts.get(self.loaded.account.key)
            if entry is None or entry.adapter is not self:
                raise RuntimeError('Discord account must be registered before dispatch')
            kind = account_job_kind('turn', self.loaded.account.key)
            if kind not in worker.registered_kinds:
                accounts, account_key = self.application.accounts, self.loaded.account.key
                async def consume_turn(job):
                    entry = accounts.get(account_key)
                    if entry is None or entry.adapter._stopping:
                        raise JobDeferred('discord_account_unavailable', 1)
                    return await entry.adapter._turn(job)
                worker.register(kind, consume_turn)
            self.cache_worker = DurableJobWorker(self.jobs, logger=self.logger, concurrency=4,
                database_calls=self._calls, poll_seconds=0.1)
            self.cache_worker.register(account_job_kind('attachment', self.loaded.account.key), self.cache.execute)
            checkpoint = await self._calls(self.store.checkpoint, self._token)
            self.gateway = self.gateway_factory(self.loaded.token, session=checkpoint, on_session=self._session)
            await self.sender.recover()
            self._task = asyncio.create_task(self._serve())
            waiter = asyncio.create_task(self.ready.wait())
            try:
                async with asyncio.timeout(30):
                    done, _ = await asyncio.wait((waiter, self._task), return_when=asyncio.FIRST_COMPLETED)
                    if self._task in done:
                        raise RuntimeError('Discord gateway startup failed')
            finally:
                waiter.cancel()
                await asyncio.gather(waiter, return_exceptions=True)
            return True
        except BaseException:
            await self.stop()
            raise

    async def _session(self, session):
        await self._calls(self.store.on_session, self._token, session)

    async def _dispatch(self, event):
        await self._ensure_current()
        self.store.identity.update(event)
        if event.event_type == 'READY':
            await self._refresh_guilds()
        await self._calls(self.store.accept, event, token=self._token)
        if event.event_type in {'READY', 'RESUMED'}:
            await self._restore_private_peers()
            self.authenticated = True
            self.ready.set()
            if event.event_type == 'READY':
                # Later gateway events wait in this loop, so what was read back is taken first.
                await self._read_back()
        self.sender.wake()

    async def _turn(self, job):
        if self._stopping:
            raise JobDeferred('discord_account_unavailable', 1)
        task = asyncio.current_task()
        self._turn_tasks.add(task)
        try:
            return await self._consume_turn(job)
        finally:
            self._turn_tasks.discard(task)

    async def _consume_turn(self, job):
        await self._ensure_current()
        with self.store.transaction() as cursor:
            row = cursor.execute('SELECT * FROM qq_official_inbound_events WHERE inbox_id=? AND account_key=?',
                (job.payload['inbox_id'], self.loaded.account.key)).fetchone()
            execution = cursor.execute('SELECT * FROM qq_official_turn_executions WHERE inbox_id=?', (row['inbox_id'],)).fetchone()
        if not self.authenticated:
            raise JobDeferred('discord_not_ready', 1)
        try:
            await self.cache.wait_for_message(EndpointKey.parse(row['endpoint_key']), row['canonical_message_id'])
        except MediaDenied as error:
            if str(error) == 'attachment_cache_pending':
                raise JobDeferred('attachment_cache_pending', 1) from None
            self.logger.warning('Discord attachment cache unavailable: %s', str(error))
        source = job
        if execution and execution['account_fencing_epoch'] < self._token.epoch and execution['state'] in {'prepared', 'executing'}:
            source = SimpleNamespace(payload=job.payload, resuming_execution_id=execution['execution_id'])
        return await self.consumer(source)

    async def _watch_lease(self):
        while True:
            await self._ensure_current()
            await asyncio.sleep(1)

    async def _maintain(self):
        while True:
            await self.services.agent_service.reconcile()
            await self.services.file_service.maintain()
            await asyncio.sleep(5)

    async def _serve(self):
        try:
            async with asyncio.TaskGroup() as group:
                for run in (self.cache_worker.run_forever, self.agent_worker.run_forever,
                            self.sender.run, self._watch_lease, self._maintain):
                    group.create_task(run())
                await self.gateway.run(self._dispatch)
                raise RuntimeError('Discord gateway stopped unexpectedly')
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self.logger.error('Discord account stopped: %s', type(error).__name__)
        finally:
            self.authenticated = False
            await self.stop()

    async def stop(self):
        if self._stopping:
            return
        self._stopping, self.authenticated = True, False
        if self._task and self._task is not asyncio.current_task():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        if self.gateway:
            await self.gateway.stop()
        for task in tuple(self._turn_tasks):
            task.cancel()
        await asyncio.gather(*self._turn_tasks, return_exceptions=True)
        if self.sender:
            await self.sender.stop()
        if self.services.agent_service:
            await self.services.agent_service.close()
            self.services.agent_service = None
        if self.services.media_service:
            await self.services.media_service.close()
            self.services.media_service = None
        if self.services.file_service:
            await self.services.file_service.close()
            self.services.file_service = None
        if self._lease:
            await self._lease_calls(self._lease.close)
        for store in (self.store, self.jobs, self.deliveries):
            if store:
                await self._calls(store.close)
        if self.rest:
            await self.rest.aclose()
        await self._calls.close()
        await self._lease_calls.close()
