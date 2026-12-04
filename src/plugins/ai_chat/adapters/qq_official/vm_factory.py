"""QQ endpoint admission and native HTTP composition for conversation VMs."""
from functools import partial
import time

from ...application.vm_lifecycle import VMLifecycle
from ...application.vm_sessions import VMSessions
from ...platform_types import ActorKey
from .vm_http import VMHTTP


def endpoint_admission(private_admission, cursor, endpoint, row):
    if endpoint.kind == 'group':
        return row['binding_state'] == 'active'
    # Endpoint access is not the private peer's human/owner authority.
    peer = ActorKey(endpoint.account, 'c2c_user', '', endpoint.native_conversation_id)
    return private_admission(cursor, endpoint, peer)


def vm_sessions(transaction, lease, *, private_admission, clock=time.time):
    return VMSessions(transaction, lease,
        endpoint_admission=partial(endpoint_admission, private_admission), clock=clock)


def vm_lifecycle(*, transaction, lease, private_admission, manager, calls, gateway, logger, clock, runtime, app):
    sessions = vm_sessions(transaction, lease, private_admission=private_admission, clock=clock)
    return VMLifecycle(sessions=sessions, manager=manager, calls=calls, gateway=gateway,
        logger=logger, clock=clock, runtime=runtime, app=app, http_factory=VMHTTP)
