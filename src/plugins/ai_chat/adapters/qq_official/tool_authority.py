"""QQ tool authorization over the account's existing owner and role evidence."""
from .message_roles import source_role


def host_owner(store, source):
    with store.transaction() as cursor:
        return store.authority.owner_for_actor(cursor, source.endpoint, source.actor) is not None


def group_login_allowed(store, source, canonical):
    with store.transaction() as cursor:
        role = source_role(cursor, source.endpoint, source.actor, canonical, now=int(store.clock()))
        return role in {'owner', 'admin'} or store.authority.owner_for_actor(cursor, source.endpoint, source.actor) is not None
