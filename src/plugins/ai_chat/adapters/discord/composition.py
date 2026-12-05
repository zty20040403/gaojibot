"""Bind the configured Discord account to the existing application index."""
from ...application.accounts import AccountRuntime, AccountServices
from .config import DiscordConfig
from .runtime import DiscordRuntime


async def start_account(context, env):
    config = DiscordConfig.from_env(env)
    if not config.enabled:
        return False
    if context.database is None:
        raise RuntimeError('Discord ingress requires durable storage')
    services = AccountServices()

    def register(runtime):
        if runtime.loaded.account.key in context.accounts:
            raise RuntimeError('Discord account already registered')
        context.accounts[runtime.loaded.account.key] = AccountRuntime(runtime, runtime.outbox, services)

    runtime = DiscordRuntime(config, context.database, application=context, logger=context.logger,
                             services=services, on_initialized=register)
    try:
        return await runtime.start()
    except BaseException:
        await runtime.stop()
        if runtime.loaded is not None:
            entry = context.accounts.get(runtime.loaded.account.key)
            if entry is not None and entry.adapter is runtime:
                del context.accounts[runtime.loaded.account.key]
        raise
