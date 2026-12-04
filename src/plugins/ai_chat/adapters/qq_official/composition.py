"""Select QQ configuration and bind its one existing account to the application."""
from ...application.accounts import AccountRuntime, AccountServices
from .config import OfficialConfig
from .host_config import HostConfiguration
from .runtime import OfficialRuntime


async def start_account(context, env):
    config = OfficialConfig.from_env(env)
    if not config.enabled:
        return False
    if context.database is None:
        raise RuntimeError("Official ingress requires durable storage")
    host_config = HostConfiguration.from_env(env)
    host = host_config.build(context, file_link_ttl_seconds=config.delivery.file_link_ttl_seconds) if host_config else None
    services = AccountServices(host=host)
    factories = {}
    if host is not None:
        await host.migration.start_native()
        factories.update(migration_factory=host.migration_factory,
            file_services_factory=host.files_factory, media_factory=host.media_factory,
            background_factory=host.background_factory)

    def register(runtime):
        context.accounts[runtime.loaded.account.key] = AccountRuntime(runtime, runtime.outbox, services)

    runtime = OfficialRuntime(config, context.database, logger=context.logger, ledger=context.message_ledger,
        journal=context.turn_journal, application=context, services=services, on_initialized=register, **factories)
    try:
        return await runtime.start()
    except BaseException:
        await runtime.stop()
        if host is not None:
            await host.close()
            await host.migration.close()
        raise
