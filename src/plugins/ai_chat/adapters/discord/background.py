"""Discord authority and wake inputs for shared background services."""
from ...application.background_agents import BackgroundAgents
from ...platform_delivery.conversation_control import state
from ...platform_delivery.lease import assert_epoch
from .notes import NOTES
from .renderer import render_plan
from .vm import system_input, vm_lifecycle


def wake_source(service, endpoint, text):
    runtime = service.runtime
    with runtime.store.transaction() as cursor:
        assert_epoch(cursor, service.token)
        route = cursor.execute('SELECT * FROM qq_official_endpoints WHERE endpoint_key=?',
                               (endpoint.key,)).fetchone()
        if route is None or endpoint.account.key != service.token.account_key:
            raise PermissionError('唤醒目标会话不可用。')
        inbound, actor = system_input(runtime.store.identity, endpoint, text, int(service.clock()),
                                      native_message_id='wake', route_epoch=route['route_epoch'])
        if not runtime.store.admitted(cursor, endpoint, actor):
            raise PermissionError('唤醒目标会话未准入。')
        if state(cursor, endpoint)['stopped']:
            raise PermissionError('会话已停止，本次唤醒不发言。')
        return inbound, actor


def background_agents(runtime, token, app):
    identity = runtime.store.identity
    return BackgroundAgents(runtime, token, app, source_role=runtime.store.source_role,
        host_owner=lambda cursor, endpoint, actor: actor.matches_endpoint(endpoint) and identity.host_owner(actor),
        vm_factory=vm_lifecycle, render=render_plan, notes=NOTES, wake_source=wake_source,
        background_notes='\n\n' + NOTES)
