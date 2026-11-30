import asyncio
from contextlib import ExitStack, closing
import secrets
import threading
import unittest
from unittest.mock import patch

from prometheus_client import CollectorRegistry, generate_latest
import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from src.bot_storage import DatabaseCalls, DatabaseError, PostgresDatabase
from src.plugins.ai_chat.database_metrics import DatabaseHealthMetrics, monitor_database_health
from src.plugins.ai_chat.storage.jobs import DurableJobStore
from tests.postgres_fixture import postgres_for_test


class DatabaseHealthTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.database = postgres_for_test(self)
        self.metrics = DatabaseHealthMetrics(self.database)
        self.registry = CollectorRegistry()
        self.registry.register(self.metrics)
        self.sample = self.registry.get_sample_value

    def test_refresh_samples_table_churn_job_families_and_open_transactions(self):
        jobs = DurableJobStore(self.database)
        self.addCleanup(jobs.close)
        with closing(self.database.store_connection()) as writer:
            cursor = writer.cursor()
            for i, kind in enumerate(('qq_official.semantic.TEST_A', 'qq_official.semantic.TEST_B', 'media.index_stickers')):
                jobs.enqueue(kind=kind, idempotency_key=f'TEST_JOB_{i}', transaction_cursor=cursor)
            cursor.execute("UPDATE durable_jobs SET status='succeeded' WHERE kind='media.index_stickers'")
            cursor.execute('SELECT pg_stat_force_next_flush()')
            writer.commit()
            cursor = writer.cursor()
            cursor.execute('SELECT pg_sleep(0.05)')  # Leave this transaction open but not executing a query.
            self.metrics.refresh()
            stats = cursor.execute("""SELECT n_dead_tup, n_live_tup FROM pg_stat_user_tables
                WHERE schemaname=current_schema() AND relname='durable_jobs'""").fetchone()
            if not cursor.execute('SELECT 1 FROM pg_replication_slots WHERE xmin IS NOT NULL').fetchall():
                self.assertEqual(self.sample('gaoji_db_replication_slot_xmin_age'), 0)
        self.assertGreaterEqual(self.sample('gaoji_db_longest_transaction_seconds'), 0.05)
        self.assertGreater(stats['n_dead_tup'], 0)
        self.assertGreater(stats['n_live_tup'], 1)
        for name, expected in [('gaoji_db_dead_tuples', stats['n_dead_tup']),
                               ('gaoji_db_dead_tuple_ratio', stats['n_dead_tup'] / stats['n_live_tup'])]:
            self.assertEqual(self.sample(name, {'table': 'durable_jobs'}), expected)
            tables = {s.labels['table'] for metric in self.registry.collect() for s in metric.samples if s.name == name}
            self.assertEqual(tables, {'durable_jobs', 'qq_official_accounts', 'scope_leases',
                                      'qq_official_turn_executions', 'qq_official_vm_sessions'})
        family = {'family': 'qq_official.semantic'}
        self.assertEqual(self.sample('gaoji_durable_jobs_pending', family), 2)
        self.assertIsNone(self.sample('gaoji_durable_jobs_pending', {'family': 'media.index_stickers'}))
        self.assertNotIn(b'TEST_', generate_latest(self.registry))
        with closing(self.database.store_connection()) as writer:
            writer.execute("UPDATE durable_jobs SET status='succeeded'")
        self.assertEqual(self.sample('gaoji_durable_jobs_pending', family), 2)  # Scrape doesn't refresh.
        self.metrics.refresh()
        self.assertIsNone(self.sample('gaoji_durable_jobs_pending', family))

    def test_failed_query_drops_previous_sample_and_logs_once_until_recovery(self):
        jobs = DurableJobStore(self.database)
        self.addCleanup(jobs.close)
        jobs.enqueue(kind='TEST_KIND', idempotency_key='TEST_JOB')
        self.metrics.refresh()
        line = b'gaoji_durable_jobs_pending{family="TEST_KIND"} 1.0'
        self.assertIn(line, generate_latest(self.registry))
        with closing(self.database.store_connection()) as writer:
            writer.execute('ALTER TABLE durable_jobs RENAME TO test_hidden_jobs')
            try:
                with self.assertLogs('src.plugins.ai_chat.database_metrics', level='WARNING') as logs:
                    self.metrics.refresh()
                    self.metrics.refresh()
                self.assertEqual(len(logs.records), 1)
                self.assertNotIn(line, generate_latest(self.registry))
                self.assertIsNotNone(self.sample('gaoji_db_longest_transaction_seconds'))
            finally:
                writer.execute('ALTER TABLE test_hidden_jobs RENAME TO durable_jobs')
        self.metrics.refresh()
        self.assertIn(line, generate_latest(self.registry))

    def test_unavailable_database_leaves_all_gauges_unset_and_scrape_works(self):
        self.metrics.refresh()
        with patch.object(self.database, 'store_connection', side_effect=DatabaseError('TEST_FAILURE')):
            with self.assertLogs('src.plugins.ai_chat.database_metrics', level='WARNING') as logs:
                self.metrics.refresh()
                self.metrics.refresh()
        self.assertEqual(len(logs.records), 4)
        self.assertEqual([s for metric in self.registry.collect() for s in metric.samples], [])
        self.assertIn(b'# TYPE gaoji_db_replication_slot_xmin_age gauge', generate_latest(self.registry))

    def test_normal_role_can_sample_but_cannot_see_other_roles_activity_details(self):
        with ExitStack() as stack:
            admin = stack.enter_context(psycopg.connect(self.database.dsn, autocommit=True))
            if not admin.execute('SELECT rolsuper FROM pg_roles WHERE rolname=current_user').fetchone()[0]:
                self.skipTest('Privilege test needs a superuser fixture to create a temporary login')
            name = 'TEST_metrics_' + secrets.token_hex(6)
            role = sql.Identifier(name)
            password = 'TEST_' + secrets.token_hex(16)
            admin.execute(sql.SQL('CREATE ROLE {} LOGIN NOSUPERUSER NOREPLICATION PASSWORD {}').format(role, sql.Literal(password)))
            stack.callback(admin.execute, sql.SQL('DROP ROLE {}').format(role))
            stack.callback(admin.execute, sql.SQL('DROP OWNED BY {}').format(role))
            admin.execute(sql.SQL('GRANT USAGE ON SCHEMA {} TO {}').format(sql.Identifier(self.database.schema), role))
            admin.execute(sql.SQL('GRANT SELECT(kind,status) ON {} TO {}').format(
                sql.Identifier(self.database.schema, 'durable_jobs'), role))
            database = stack.enter_context(closing(PostgresDatabase(
                make_conninfo(self.database.dsn, user=name, password=password), schema=self.database.schema)))
            writer = stack.enter_context(closing(database.store_connection()))
            cursor = writer.cursor()
            self.assertTrue(cursor.execute("""SELECT NOT rolsuper AND NOT rolreplication
                AND NOT pg_has_role(current_user, 'pg_read_all_stats', 'usage')
                FROM pg_roles WHERE rolname=current_user""").fetchone()[0])
            self.assertTrue(cursor.execute('''SELECT state IS NULL AND xact_start IS NULL
                FROM pg_stat_activity WHERE pid=?''', (admin.info.backend_pid,)).fetchone()[0])
            cursor.execute('SELECT pg_sleep(0.02)')
            metrics = DatabaseHealthMetrics(database)
            metrics.refresh()
            self.assertFalse(metrics.failed)
            self.assertTrue(all(metric.samples for metric in metrics.collect() if not metric.name.endswith('_pending')))
            longest = next(metric for metric in metrics.collect() if metric.name.endswith('_seconds'))
            self.assertGreaterEqual(longest.samples[0].value, 0.02)

    async def test_monitor_refreshes_off_loop_waits_a_minute_and_unregisters_on_cancel(self):
        calls = DatabaseCalls()
        self.addAsyncCleanup(calls.close)
        registry = CollectorRegistry()
        loop_thread = threading.get_ident()
        refresh = DatabaseHealthMetrics.refresh
        threads = []

        def sample(metrics):
            threads.append(threading.get_ident())
            refresh(metrics)

        async def sleep(seconds):
            self.assertEqual(seconds, 60)
            self.assertIsNotNone(registry.get_sample_value('gaoji_db_replication_slot_xmin_age'))
            raise asyncio.CancelledError

        with patch.object(DatabaseHealthMetrics, 'refresh', sample), patch(
                'src.plugins.ai_chat.database_metrics.asyncio.sleep', sleep):
            with self.assertRaises(asyncio.CancelledError):
                await monitor_database_health(self.database, calls, registry)
        self.assertEqual(len(threads), 1)
        self.assertNotEqual(threads[0], loop_thread)
        self.assertEqual(generate_latest(registry), b'')
