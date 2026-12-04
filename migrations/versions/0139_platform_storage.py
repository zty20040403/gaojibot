"""Allow account-owned storage for a second platform without moving QQ rows."""
from alembic import op

revision = '0139_platform_storage'
down_revision = '0138_turn_tail_cuts'
branch_labels = depends_on = None


OWNERSHIP = """CHECK (
    (target_platform<>'qq-official' AND account_key IS NULL AND endpoint_key IS NULL
        AND plan_id IS NULL AND part_index IS NULL AND requester_actor_key IS NULL
        AND endpoint_generation IS NULL AND route_epoch IS NULL AND capability_revision IS NULL
        AND purpose IS NULL AND payload_mode IS NULL AND variant IS NULL AND payload_digest IS NULL
        AND digest_scheme IS NULL AND digest_key_id IS NULL AND priority IS NULL AND expires_at IS NULL
        AND wait_reason IS NULL AND claim_epoch IS NULL AND current_attempt_id IS NULL
        AND auth_retries_used=0 AND transient_retries_used=0 AND NOT format_fallback_used
        AND status<>'accepted')
    OR (target_platform='qq-official' AND account_key IS NOT NULL AND endpoint_key IS NOT NULL
        AND plan_id IS NOT NULL AND part_index IS NOT NULL AND requester_actor_key IS NOT NULL
        AND endpoint_generation IS NOT NULL AND route_epoch IS NOT NULL AND capability_revision IS NOT NULL
        AND purpose IS NOT NULL AND payload_mode IS NOT NULL AND variant IS NOT NULL AND payload_digest IS NOT NULL
        AND digest_scheme IS NOT NULL AND priority IS NOT NULL AND expires_at IS NOT NULL))"""

ATTEMPTS = """CHECK (account_key IS NULL OR (
    attempt>=1 AND fencing_epoch>=1 AND endpoint_generation>=1 AND route_epoch>=1 AND capability_revision>=1
    AND state IN ('reserved','dispatched','accepted','committed','confirmed_unaccepted','cancelled_unsent','ambiguous')
    AND acceptance IN ('unknown','confirmed_no','confirmed_yes')
    AND ((state IN ('accepted','committed'))=(acceptance='confirmed_yes'))
    AND ((state IN ('confirmed_unaccepted','cancelled_unsent'))=(acceptance='confirmed_no'))
    AND send_mode IN ('passive','proactive')
    AND ((send_mode='passive' AND msg_seq IS NOT NULL
            AND msg_seq BETWEEN 1 AND 65535 AND window_charge_state IN ('none','reserved','spent','released'))
        OR (send_mode='proactive' AND window_id IS NULL AND msg_seq IS NULL AND window_charge_state='none'))
    AND payload_mode IN ('persistent','ephemeral','protected') AND payload_digest ~ '^[a-f0-9]{64}$'
    AND ((payload_mode IN ('persistent','protected') AND digest_scheme='sha256' AND digest_key_id IS NULL
            AND wire_payload_json IS NOT NULL AND octet_length(wire_payload_json) BETWEEN 1 AND 4194304)
        OR (payload_mode='ephemeral' AND digest_scheme='hmac_sha256_v1' AND wire_payload_json IS NULL
            AND digest_key_id IS NOT NULL AND digest_key_id ~ '^[A-Za-z0-9_-]{1,64}$' AND detail=''))
    AND send_by_at>=started_at AND (dispatched_at IS NULL OR dispatched_at>=started_at)
    AND (failure_category IS NULL OR failure_category ~ '^[a-z0-9_]{1,80}$')
    AND (failure_stage IS NULL OR failure_stage ~ '^[a-z0-9_]{1,80}$')
    AND (http_status IS NULL OR http_status BETWEEN 100 AND 599)
    AND (request_id IS NULL OR request_id ~ '^[A-Za-z0-9_-]{1,128}$')
    AND ((bot_actor_key IS NULL AND bot_identity_source IS NULL AND bot_identity_revision IS NULL)
        OR (bot_actor_key IS NOT NULL AND octet_length(bot_actor_key) BETWEEN 1 AND 1280
            AND bot_identity_source IS NOT NULL AND bot_identity_source ~ '^[a-z0-9_]{1,80}$'
            AND bot_identity_revision IS NOT NULL AND bot_identity_revision>=1))))"""


def replace_check(table, name, check):
    op.execute(f'ALTER TABLE {table} DROP CONSTRAINT {name}')
    op.execute(f'ALTER TABLE {table} ADD CONSTRAINT {name} {check}')


def upgrade():
    # The default only backfills existing rows; new rows name their platform from AccountKey.
    op.execute("ALTER TABLE qq_official_accounts ADD COLUMN platform TEXT NOT NULL DEFAULT 'qq-official'")
    op.execute('ALTER TABLE qq_official_accounts ALTER COLUMN platform DROP DEFAULT')
    op.execute('ALTER TABLE qq_official_accounts ADD COLUMN gateway_resume_url TEXT')
    op.execute('ALTER TABLE qq_official_accounts ADD CONSTRAINT uq_accounts_platform UNIQUE(account_key,platform)')
    replace_check('deliveries', 'ck_deliveries_official_ownership', OWNERSHIP.replace(
        "target_platform<>'qq-official'", "target_platform NOT IN ('qq-official','discord')"
    ).replace("target_platform='qq-official' AND account_key IS NOT NULL", "account_key IS NOT NULL"))
    replace_check('delivery_plans', 'delivery_plans_idempotency_key_check',
                  "CHECK (idempotency_key ~ '^(qqp1|dp1):[a-f0-9]{64}$')")
    replace_check('delivery_attempts', 'ck_delivery_attempts_official_fields', ATTEMPTS.replace(
        "send_mode IN ('passive','proactive')", "send_mode IN ('passive','proactive','native')"
    ).replace(
        "OR (send_mode='proactive' AND window_id IS NULL AND msg_seq IS NULL AND window_charge_state='none'))",
        "OR (send_mode='proactive' AND window_id IS NULL AND msg_seq IS NULL AND window_charge_state='none') "
        "OR (send_mode='native' AND window_id IS NULL AND msg_seq IS NULL AND window_charge_state='none'))",
    ))


def non_qq_key_rows(db):
    columns = db.exec_driver_sql("""SELECT c.relname,a.attname FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid
        WHERE n.nspname=current_schema() AND c.relkind IN ('r','p') AND a.attnum>0 AND NOT a.attisdropped
          AND a.atttypid='text'::regtype""").fetchall()
    quote = db.dialect.identifier_preparer.quote
    for table, column in columns:
        if column.endswith('account_key'):
            prefix = 'account:v1:["'
        elif column.endswith(('endpoint_key', 'scope_key', 'actor_key')):
            kind = 'endpoint' if column.endswith('endpoint_key') else 'scope' if column.endswith('scope_key') else 'actor'
            prefix = kind + ':v1:["account:v1:[\\"'
        else:
            continue
        qq = prefix + 'qq-official' + ('",' if column.endswith('account_key') else '\\",')
        onebot = prefix + 'onebot-v11' + ('",' if column.endswith('account_key') else '\\",')
        name = quote(column)
        query = (f'SELECT 1 FROM {quote(table)} WHERE left({name},length(%s))=%s '
                 f'AND left({name},length(%s))<>%s AND left({name},length(%s))<>%s LIMIT 1')
        if db.exec_driver_sql(query, (prefix, prefix, qq, qq, onebot, onebot)).first():
            return True
    return False


def downgrade():
    db = op.get_bind()
    if db.exec_driver_sql("SELECT 1 FROM qq_official_accounts WHERE platform<>'qq-official' OR gateway_resume_url IS NOT NULL LIMIT 1").first():
        raise RuntimeError('platform_storage_downgrade_requires_export_of_non_qq_accounts_or_resume_urls')
    if db.exec_driver_sql("""SELECT 1 FROM conversations WHERE platform='discord'
        UNION ALL SELECT 1 FROM principal_identities WHERE platform='discord'
        UNION ALL SELECT 1 FROM deliveries WHERE target_platform='discord' LIMIT 1""").first() or non_qq_key_rows(db):
        raise RuntimeError('platform_storage_downgrade_requires_export_of_non_qq_rows')
    if db.exec_driver_sql("SELECT 1 FROM delivery_plans WHERE left(idempotency_key,4)='dp1:' LIMIT 1").first():
        raise RuntimeError('platform_storage_downgrade_requires_export_of_dp1_plans')
    if db.exec_driver_sql("SELECT 1 FROM delivery_attempts WHERE send_mode='native' LIMIT 1").first():
        raise RuntimeError('platform_storage_downgrade_requires_export_of_native_attempts')
    replace_check('delivery_attempts', 'ck_delivery_attempts_official_fields', ATTEMPTS)
    replace_check('delivery_plans', 'delivery_plans_idempotency_key_check',
                  "CHECK (idempotency_key ~ '^qqp1:[a-f0-9]{64}$')")
    replace_check('deliveries', 'ck_deliveries_official_ownership', OWNERSHIP)
    op.execute('ALTER TABLE qq_official_accounts DROP CONSTRAINT uq_accounts_platform')
    op.execute('ALTER TABLE qq_official_accounts DROP COLUMN gateway_resume_url')
    op.execute('ALTER TABLE qq_official_accounts DROP COLUMN platform')
