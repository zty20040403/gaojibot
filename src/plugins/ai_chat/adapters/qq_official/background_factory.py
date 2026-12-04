"""QQ authorization, rendering, notes and wake-source composition."""
from functools import partial

from ...application.background_agents import BackgroundAgents
from ...message_ir import MessageBody, TextNode
from ...platform_delivery.conversation_control import state
from ...platform_delivery.lease import assert_epoch
from ...platform_types import ActorKey, InboundMessage
from .message_roles import source_role
from .notes import NOTES
from .renderer import render_plan


def host_owner(store, cursor, endpoint, actor):
    authority = getattr(store, 'authority', None)
    return authority is not None and authority.owner_for_actor(cursor, endpoint, actor) is not None


def background_agents(runtime, token, app):
    from .vm_lifecycle import OfficialVMLifecycle
    return BackgroundAgents(runtime, token, app, source_role=source_role,
        host_owner=partial(host_owner, runtime.store), vm_factory=OfficialVMLifecycle,
        render=render_plan, notes=NOTES, wake_source=wake_input)


def wake_input(service, endpoint, text):
    runtime = service.runtime
    with runtime.store.transaction() as cursor:
        assert_epoch(cursor, service.token)
        route = cursor.execute(
            'SELECT * FROM qq_official_endpoints WHERE endpoint_key=?',
            (endpoint.key,),
        ).fetchone()
        if route is None or endpoint.account.key != service.token.account_key:
            raise PermissionError('唤醒目标会话不可用。')
        if endpoint.kind == 'private':
            peer = ActorKey(endpoint.account, 'c2c_user', '', endpoint.native_conversation_id)
            if not runtime.store.admitted(cursor, endpoint, peer):
                raise PermissionError('私聊会话未准入。')
        else:
            peer = ActorKey(endpoint.account, 'group_member', endpoint.native_conversation_id, 'container')
            if not runtime.store.admitted(cursor, endpoint, peer):
                raise PermissionError('群会话未准入。')
        if state(cursor, endpoint)['stopped']:
            raise PermissionError('会话已停止，本次唤醒不发言。')
        inbound = InboundMessage(
            endpoint=endpoint,
            actor=peer,
            event_id=None,
            native_message_id='wake',
            sender_display='system',
            platform_role='member',
            body=MessageBody((TextNode(0, text),)),
            mentions_bot=False,
            reply_to_native_message_id=None,
            occurred_at=int(service.clock()),
            reply_credential=None,
            route_epoch=route['route_epoch'],
        )
        return inbound, peer
