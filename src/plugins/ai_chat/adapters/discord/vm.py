"""Discord endpoint admission for the shared conversation VM lifecycle."""
from functools import partial
import time
import hashlib
import json

from ...platform_delivery.identity_store import snapshot
from ...message_ir import MessageBody, TextNode
from .renderer import render_plan
from .files import FileUploadError

from ...application.vm_api import VMDenied
from ...application.vm_http import VMHTTP as SharedVMHTTP
from ...application.vm_lifecycle import VMLifecycle
from ...application.vm_sessions import VMSessions
from ...delivery_types import digest, stable_json
from ...platform_types import InboundMessage


def endpoint_admission(admission, cursor, endpoint, row):
    # A Discord DM channel ID is not a user ID.  VM access is endpoint-only;
    # the persisted route and authenticated channel cache must both be current.
    return (endpoint.account.platform == 'discord' and row['binding_state'] == 'active'
            and row['membership_state'] == 'present' and admission(cursor, endpoint, None))


def vm_sessions(transaction, lease, *, private_admission, clock=time.time):
    return VMSessions(transaction, lease,
        endpoint_admission=partial(endpoint_admission, private_admission), clock=clock)


def vm_plan_idem(account_key, endpoint_key, request_id):
    return 'dp1:' + digest(stable_json([account_key, endpoint_key, 'vm:' + request_id]))


class VMHTTP(SharedVMHTTP):
    def __init__(self, lifecycle, runtime, app, logger):
        super().__init__(lifecycle, runtime, app, logger, plan_idem=vm_plan_idem,
                         upload_error=FileUploadError)

    def _check(self, cursor, current, generation):
        self.sessions.check(cursor, current)
        if self.lifecycle.api.actions._capture(cursor, current) != generation:
            raise VMDenied('conversation_stopped_or_replaced')
        return snapshot(cursor, current.endpoint.account).bot_actor

    def _remember(self, cursor, ref, meta):
        plan = cursor.execute('SELECT manifest_json FROM delivery_plans WHERE plan_id=?', (ref.plan_id,)).fetchone()
        manifest = json.loads(plan['manifest_json'])
        if ref.created:
            manifest['vm_request'] = meta
            encoded = stable_json(manifest)
            cursor.execute('UPDATE delivery_plans SET manifest_json=?,manifest_digest=? WHERE plan_id=?',
                (encoded, digest(encoded), ref.plan_id))
        elif manifest.get('vm_request') != meta:
            raise VMDenied('vm_request_conflict', 409)
        return ref.plan_id, ref.delivery_ids[0]

    def _enqueue_say(self, current, *, generation, request_id, text):
        if not isinstance(text, str) or not text.strip() or len(text) > 1800:
            raise ValueError('invalid_vm_text')
        with self.sessions.transaction() as cursor:
            actor = self._check(cursor, current, generation)
            ref = self.runtime.outbox.enqueue(self.sessions.lease,
                rendered=render_plan(MessageBody((TextNode(0, text),)), current.endpoint), requester=actor,
                logical_key='vm:' + request_id, source_scope_key=current.scope_key,
                expires_at=int(self.sessions.clock()) + 3600, purpose='background_result',
                source_proof=current, transaction_cursor=cursor)
            return self._remember(cursor, ref, {'kind': 'say', 'request_id': request_id, 'text': text})

    def _enqueue_file(self, current, *, generation, request_id, path, filename, content, uploaded, image=False):
        with self.sessions.transaction() as cursor:
            actor = self._check(cursor, current, generation)
            ref = self.runtime.outbox.enqueue_media(self.sessions.lease, endpoint=current.endpoint,
                requester=actor, filename=filename, sha256=hashlib.sha256(content).hexdigest(),
                byte_size=len(content), mime=uploaded.mime, uploaded=uploaded, logical_key='vm:' + request_id,
                source_scope_key=current.scope_key, expires_at=int(self.sessions.clock()) + 3600,
                source_generation=generation, source_proof=current, transaction_cursor=cursor)
            return self._remember(cursor, ref, {'kind': 'send_image' if image else 'send_file',
                'request_id': request_id, 'path': path, 'filename': filename})


def system_input(identity, endpoint, text, now, *, native_message_id, route_epoch=0):
    actor = identity.system_actor(endpoint)
    return InboundMessage(endpoint=endpoint, actor=actor, event_id=None, native_message_id=native_message_id,
        sender_display='system', platform_role='member', body=MessageBody((TextNode(0, text),)),
        mentions_bot=False, reply_to_native_message_id=None, occurred_at=now, reply_credential=None,
        route_epoch=route_epoch), actor


def vm_lifecycle(*, transaction, lease, private_admission, manager, calls, gateway, logger, clock, runtime, app):
    sessions = vm_sessions(transaction, lease, private_admission=private_admission, clock=clock)
    def tool_inbound(endpoint):
        return system_input(runtime.store.identity, endpoint, '', int(clock()), native_message_id='container')[0]
    return VMLifecycle(sessions=sessions, manager=manager, calls=calls, gateway=gateway,
        logger=logger, clock=clock, runtime=runtime, app=app, http_factory=VMHTTP, tool_inbound=tool_inbound)
