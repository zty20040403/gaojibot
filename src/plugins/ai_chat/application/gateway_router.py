"""Route the shared job gateway and sandbox callbacks to the owning account."""
from dataclasses import dataclass

from ..job_gateway import JobGateway
from ..pi_engine import BackgroundModelSettings, background_route, upstream_profile
from .vm_sessions import fingerprint


@dataclass
class GatewayAccount:
    agent: object
    lifecycle: object = None


class GatewayRouter:
    def __init__(self, database, calls, manager, app):
        self.database, self.calls, self.manager, self.app = database, calls, manager, app
        self.accounts = {}
        self.closed = False

    def register_agent(self, account_key, agent):
        self.accounts[account_key] = GatewayAccount(agent)

    def unregister_agent(self, account_key, agent):
        entry = self.accounts.get(account_key)
        if entry is not None and entry.agent is agent:
            del self.accounts[account_key]

    def register_lifecycle(self, account_key, lifecycle):
        self.accounts[account_key].lifecycle = lifecycle

    def unregister_lifecycle(self, account_key, lifecycle):
        entry = self.accounts.get(account_key)
        if entry is not None and entry.lifecycle is lifecycle:
            entry.lifecycle = None

    def billing(self, channel):
        return self.accounts[channel.source['account_key']].agent.billing(channel)

    def _query(self, sql, value):
        connection = self.database.store_connection()
        try:
            row = connection.execute(sql, (value,)).fetchone()
            return row['account_key'] if row is not None else None
        finally:
            connection.close()

    def token_account(self, token):
        return self._query('''SELECT e.account_key FROM qq_official_vm_sessions s
            JOIN qq_official_endpoints e ON e.endpoint_key=s.endpoint_key WHERE s.token_hash=?''', fingerprint(token))

    def owner_account(self, owner):
        prefix = 'qqo:conversation:'
        if not owner.startswith(prefix):
            return None
        return self._query('''SELECT account_key FROM qq_official_endpoints
            WHERE encode(sha256(convert_to(endpoint_key,'UTF8')),'hex')=?''', owner[len(prefix):])

    async def authorize(self, token, *, write=False):
        account_key = await self.calls(self.token_account, token)
        entry = self.accounts.get(account_key)
        if entry is None or entry.lifecycle is None:
            raise PermissionError('vm_token_invalid')
        return await entry.lifecycle.api.authorize(token, write=write)

    async def handle(self, request):
        lifecycle = self.accounts[request.state.channel.identity.endpoint.account.key].lifecycle
        return await lifecycle.http.handle(request)

    def tool_session(self, scope):
        lifecycle = self.accounts[scope.identity.endpoint.account.key].lifecycle
        return lifecycle.tool_session(scope)

    async def owns(self, owner, account_key):
        return await self.calls(self.owner_account, owner) == account_key

    async def _event(self, event, owner, sandbox_id, **kwargs):
        account_key = await self.calls(self.owner_account, owner)
        entry = self.accounts.get(account_key)
        if entry is None or entry.lifecycle is None:
            if event in {'starting', 'ready'}:
                raise PermissionError('vm_endpoint_unavailable')
            return True if event == 'stopping' else None
        return await getattr(entry.lifecycle, event)(owner, sandbox_id, **kwargs)

    async def starting(self, owner, sandbox_id, **kwargs):
        return await self._event('starting', owner, sandbox_id, **kwargs)

    async def ready(self, owner, sandbox_id, **kwargs):
        return await self._event('ready', owner, sandbox_id, **kwargs)

    async def stopping(self, owner, sandbox_id, **kwargs):
        return await self._event('stopping', owner, sandbox_id, **kwargs)

    async def failed(self, owner, sandbox_id, **kwargs):
        return await self._event('failed', owner, sandbox_id, **kwargs)

    async def stopped(self, owner, sandbox_id, **kwargs):
        return await self._event('stopped', owner, sandbox_id, **kwargs)

    async def close(self):
        self.closed = True
        if self.manager.conversation_lifecycle is self:
            self.manager.conversation_lifecycle = None


def build_gateway(app):
    router = GatewayRouter(app.database, app.db_call, app.sandbox_manager, app)
    settings = app.settings
    models = BackgroundModelSettings(app.model_preferences, settings)
    gateway = JobGateway(port=settings.background_gateway_port,
        upstream=lambda: upstream_profile(app.model_catalog, settings),
        route=lambda candidate: background_route(app.model_catalog, candidate),
        model=lambda: (models.chain(), models.get()[1]), logger=app.logger,
        billing=router.billing, vm_authority=router, vm_handler=router.handle,
        vm_tool_session=router.tool_session)
    return gateway, router
