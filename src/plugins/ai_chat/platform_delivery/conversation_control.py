"""Physical-endpoint conversation generations and execution permission."""

def state(cursor, endpoint):
    row = cursor.execute('SELECT stopped,stop_generation FROM conversation_settings WHERE scope_key=?',
        (endpoint.scope.key,)).fetchone()
    return dict(row) if row else {'stopped':False,'stop_generation':0}


def permitted(cursor, endpoint, *, canonical=None, generation=None, commands=False):
    current = state(cursor,endpoint)
    source = cursor.execute('''SELECT conversation_generation,conversation_stopped,turn_text FROM qq_official_inbound_events
        WHERE endpoint_key=? AND canonical_message_id=?''',(endpoint.key,canonical)).fetchone() if canonical is not None else None
    if commands and source and (source['turn_text'] or '').lstrip().startswith(('/', '!')):
        return True
    if current['stopped'] or generation is not None and generation != current['stop_generation']:
        return False
    # Persisted child tasks/artifacts carry their own creation generation; a
    # future scheduled occurrence may legitimately cite an older chat message.
    return generation is not None or source is None or (not source['conversation_stopped'] and source['conversation_generation']==current['stop_generation'])
