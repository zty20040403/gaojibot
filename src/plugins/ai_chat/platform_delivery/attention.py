"""Attention ranges attached to a physical endpoint's ledger activity."""

HOT_LOOK_SECONDS = 3
QUIET_LOOK_SECONDS = 600


def record_group_activity(cursor, endpoint, canonical, now, *, direct):
    """The ledger transaction already holds this physical endpoint's row lock."""
    if endpoint.kind != 'group':return
    if direct:
        # A late @ can promote an older message while newer work is pending.
        cursor.execute('''UPDATE qq_official_endpoints SET
            interest_after_lull=0,
            attention_cursor=GREATEST(attention_cursor,?),
            attention_end=GREATEST(attention_end,?),
            attention_next_at=CASE WHEN attention_end>GREATEST(attention_cursor,?)
                THEN attention_next_at ELSE NULL END,
            attention_activity_at=GREATEST(COALESCE(attention_activity_at,0),?),
            attention_suppressed_through=GREATEST(attention_suppressed_through,?)
            WHERE endpoint_key=?''',(canonical,canonical,canonical,now,canonical,endpoint.key))
        return
    row=cursor.execute('''SELECT attention_cursor,attention_end,attention_next_at,attention_activity_at
        FROM qq_official_endpoints WHERE endpoint_key=?''',(endpoint.key,)).fetchone()
    gap=None if row['attention_activity_at'] is None else now-row['attention_activity_at']
    # The fresh source expires in 30s; a long idle hint cannot delay it beyond that.
    interval=HOT_LOOK_SECONDS if gap is None or gap<=15 or gap>=QUIET_LOOK_SECONDS else min(20,gap)
    due=now+interval
    hint=row['attention_next_at']
    if hint is not None and (row['attention_end']>row['attention_cursor'] or hint>now):
        due=min(hint,due)
    cursor.execute('''UPDATE qq_official_endpoints SET attention_end=?,attention_next_at=?,attention_activity_at=?,interest_after_lull=?
        WHERE endpoint_key=?''',(canonical,due,now,canonical if gap is not None and gap>=QUIET_LOOK_SECONDS else 0,endpoint.key))


def due_group(cursor, account_key, now):
    return cursor.execute('''SELECT * FROM qq_official_endpoints
                WHERE account_key=? AND kind='group' AND attention_end>attention_cursor
                    AND attention_next_at<=?
                ORDER BY attention_next_at,endpoint_key LIMIT 1 FOR UPDATE SKIP LOCKED''',
                (account_key,now)).fetchone()


def advance_attention(cursor, endpoint_key, end, now, previous):
    interval=(min(QUIET_LOOK_SECONDS,max(10,(now-previous['created_at'])*2))
              if previous is not None else 10)
    cursor.execute('''UPDATE qq_official_endpoints SET attention_cursor=?,attention_next_at=?
                WHERE endpoint_key=?''',(end,now+interval,endpoint_key))
