"""Bind each account's health surface to the application lifespan."""

async def start_application_diagnostics(app,context):
    for account in context.accounts.values():
        if account.services.diagnostics is not None:raise RuntimeError('application_diagnostics_already_started')
        account.services.diagnostics=account.adapter.register_diagnostics(app,account)
        if account.services.diagnostics is not None:
            await account.services.diagnostics.start()
