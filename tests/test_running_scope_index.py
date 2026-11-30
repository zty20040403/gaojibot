import unittest

from alembic import command

from tests import test_qq_official_outbox_migration as migration

BASE = '0135_retire_grant_anchors'
HEAD = '0136_running_scope_index'
INDEX = 'idx_durable_jobs_running_scope'


class RunningScopeIndexTests(unittest.TestCase):
    def test_upgrade_preserves_existing_index_and_downgrade_removes_it(self):
        schema = migration.owned_schema()
        self.addCleanup(migration.drop, schema)
        migration.migrate(schema, HEAD)
        with migration.connect(schema) as conn:
            oid, definition = conn.execute('SELECT %s::regclass::oid, pg_get_indexdef(%s::regclass)',
                                           (INDEX, INDEX)).fetchone()
            self.assertIn("(scope_key, kind) WHERE (status = 'running'::text)", definition)

        # Re-run the migration body against an index that already exists in this schema.
        with migration.migration_environment(schema, migration.checked_test_dsn()):
            command.stamp(migration.config(), BASE)
        migration.migrate(schema, HEAD)
        with migration.connect(schema) as conn:
            self.assertEqual(conn.execute('SELECT %s::regclass::oid', (INDEX,)).fetchone()[0], oid)
        migration.migrate(schema, BASE, downgrade=True)
        with migration.connect(schema) as conn:
            self.assertIsNone(conn.execute('SELECT to_regclass(%s)', (INDEX,)).fetchone()[0])

    def test_per_scope_claim_count_uses_partial_index_with_many_finished_jobs(self):
        schema = migration.owned_schema()
        self.addCleanup(migration.drop, schema)
        migration.migrate(schema, HEAD)
        with migration.connect(schema) as conn:
            conn.execute('''INSERT INTO durable_jobs (kind,scope_key,status,idempotency_key,
                    next_attempt_at,created_at,updated_at,finished_at)
                SELECT 'TEST_KIND','TEST_SCOPE_' || (i % 200),
                    CASE WHEN i<=20000 THEN 'succeeded' WHEN i<=20400 THEN 'running' ELSE 'pending' END,
                    'TEST_JOB_' || i,0,0,0,CASE WHEN i<=20000 THEN 1 END FROM generate_series(1,20500) AS i''')
            conn.execute('ANALYZE durable_jobs')
            plan = conn.execute('''EXPLAIN SELECT job_id FROM durable_jobs WHERE status='pending'
                AND (SELECT COUNT(*) FROM durable_jobs active WHERE active.scope_key=durable_jobs.scope_key
                     AND active.kind=durable_jobs.kind AND active.status='running') < 3''').fetchall()
            self.assertIn(INDEX, '\n'.join(line for line, in plan))
