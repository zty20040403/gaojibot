"""Decode bot identity evidence from authenticated QQ READY or self API data."""
from ...platform_delivery.identity_store import observe_identity


def _observe(cursor, token, user, now, source):
    def native_id():
        if not isinstance(user, dict) or not isinstance(user.get('id'), str) or not user['id'] or user.get('bot') is False:
            return None
        return user['id']

    return observe_identity(cursor, token, native_id, now, source)


def observe_ready(cursor, token, payload, now):
    data = payload.get('d', {}) if isinstance(payload, dict) else {}
    return _observe(cursor, token, data.get('user'), now, 'ready')


def observe_self_api(cursor, token, payload, now):
    return _observe(cursor, token, payload, now, 'self_api')
