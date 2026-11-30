"""Database health samples. Scrapes only read the last completed refresh."""
import asyncio
from contextlib import closing
import logging

from prometheus_client.core import GaugeMetricFamily

from src.bot_storage import DatabaseError


class DatabaseHealthMetrics:
    def __init__(self, database):
        self.database = database
        self.samples = ()
        self.failed = set()

    def collect(self):
        return self.samples

    def _rows(self, source, query):
        try:
            with closing(self.database.store_connection()) as connection:
                cursor = connection.cursor()
                cursor.execute('SET TRANSACTION READ ONLY')
                cursor.execute("SET LOCAL statement_timeout = '2s'")
                rows = cursor.execute(query).fetchall()
        except DatabaseError as exc:
            if source not in self.failed:
                logging.getLogger(__name__).warning('Cannot sample %s: %s', source, type(exc.__cause__ or exc).__name__)
                self.failed.add(source)
            return []
        self.failed.discard(source)
        return rows

    def refresh(self):
        slot = GaugeMetricFamily('gaoji_db_replication_slot_xmin_age', 'Oldest replication slot xmin age in transactions.')
        for row in self._rows('pg_replication_slots', '''
            SELECT coalesce(max(age(xmin)), 0) FROM pg_catalog.pg_replication_slots'''):
            slot.add_metric([], row[0])

        ratio = GaugeMetricFamily('gaoji_db_dead_tuple_ratio', 'Estimated dead tuples per live tuple.', labels=['table'])
        dead = GaugeMetricFamily('gaoji_db_dead_tuples', 'Estimated dead tuple count.', labels=['table'])
        for row in self._rows('pg_stat_user_tables', '''
            SELECT relname, n_dead_tup, n_dead_tup::float8 / greatest(n_live_tup, 1)
            FROM pg_catalog.pg_stat_user_tables WHERE schemaname = current_schema()
            AND relname IN ('durable_jobs', 'qq_official_accounts', 'scope_leases',
                            'qq_official_turn_executions', 'qq_official_vm_sessions')'''):
            dead.add_metric([row[0]], row[1])
            ratio.add_metric([row[0]], row[2])

        longest = GaugeMetricFamily('gaoji_db_longest_transaction_seconds', 'Age of the oldest visible open transaction or active query.')
        for row in self._rows('pg_stat_activity', '''
            SELECT coalesce(extract(epoch FROM clock_timestamp() - min(coalesce(xact_start, query_start))), 0)
            FROM pg_catalog.pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()
            AND state <> 'idle' AND (xact_start IS NOT NULL OR state = 'active')'''):
            longest.add_metric([], row[0])

        pending = GaugeMetricFamily('gaoji_durable_jobs_pending', 'Pending durable jobs by kind family.', labels=['family'])
        for row in self._rows('durable_jobs', '''
            SELECT array_to_string((string_to_array(kind, '.'))[1:2], '.') AS family, count(*)
            FROM durable_jobs WHERE status = 'pending' GROUP BY family'''):
            pending.add_metric([row[0]], row[1])
        self.samples = slot, ratio, dead, longest, pending


async def monitor_database_health(database, db_call, registry):
    metrics = DatabaseHealthMetrics(database)
    registry.register(metrics)
    try:
        while True:
            await db_call(metrics.refresh)
            await asyncio.sleep(60)
    finally:
        registry.unregister(metrics)
