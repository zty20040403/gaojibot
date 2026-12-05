"""The same pair of platform accounts competes across actual OS processes."""
import multiprocessing
import os
import unittest

from src.bot_storage import PostgresDatabase
from src.plugins.ai_chat.platform_delivery.lease import DedicatedAccountLease, assert_epoch
from src.plugins.ai_chat.platform_delivery.store import AccountEndpointStore
from src.plugins.ai_chat.platform_types import AccountKey
from tests.postgres_fixture import postgres_for_test


ACCOUNTS = (
    AccountKey('qq-official', 'TEST_SAME_APP', 'test'),
    AccountKey('discord', 'TEST_SAME_APP', 'test'),
)


def compete(dsn, schema, index, start, release, results):
    database = PostgresDatabase(dsn, schema=schema, max_size=2)
    store = AccountEndpointStore(database)
    leases = []
    try:
        start.wait(timeout=15)
        owned = {}
        for account in (ACCOUNTS if index == 0 else ACCOUNTS[::-1]):
            lease = DedicatedAccountLease(dsn, account, schema=schema)
            leases.append(lease)
            token = lease.acquire()
            if token is not None:
                with store.transaction() as cursor:
                    assert_epoch(cursor, token, for_update=True)
                    cursor.execute('UPDATE qq_official_accounts SET updated_at=? WHERE account_key=?',
                                   (100 + index, account.key))
                owned[account.platform] = (token.epoch, token.backend_pid, lease.probe())
        results.put((os.getpid(), index, owned))
        if not release.wait(timeout=30):
            raise TimeoutError('TEST_RELEASE_TIMEOUT')
    finally:
        for lease in leases:
            lease.close()
        store.close()
        database.close()


class CrossProcessLeaseTests(unittest.TestCase):
    def test_two_processes_each_account_has_one_fenced_owner(self):
        database = postgres_for_test(self)
        store = AccountEndpointStore(database)
        self.addCleanup(store.close)
        for account in ACCOUNTS:
            store.ensure_account(account)

        context = multiprocessing.get_context('spawn')
        start, release, results = context.Barrier(2), context.Event(), context.Queue()
        processes = [context.Process(target=compete,
            args=(database.dsn, database.schema, index, start, release, results)) for index in range(2)]
        for process in processes:
            process.start()
        try:
            reports = [results.get(timeout=25) for _ in processes]
            self.assertEqual(len({report[0] for report in reports}), 2)
            for account in ACCOUNTS:
                owners = [(index, owned[account.platform]) for _, index, owned in reports
                          if account.platform in owned]
                self.assertEqual(len(owners), 1)
                index, (epoch, backend_pid, current) = owners[0]
                self.assertTrue(current)
                self.assertFalse(store.unpause(account))
                with store.transaction() as cursor:
                    row = cursor.execute('''SELECT fencing_epoch,lock_backend_pid,updated_at
                        FROM qq_official_accounts WHERE account_key=?''', (account.key,)).fetchone()
                self.assertEqual((row['fencing_epoch'], row['lock_backend_pid'], row['updated_at']),
                                 (epoch, backend_pid, 100 + index))
        finally:
            release.set()
            for process in processes:
                process.join(timeout=15)
                if process.is_alive():
                    process.terminate()
                    process.join()
            results.close()
        self.assertEqual([process.exitcode for process in processes], [0, 0])
