"""Real local PostgreSQL checks for the dedicated account fence and ingress DDL."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
import os
from pathlib import Path
from time import monotonic, sleep
import unittest
from unittest.mock import Mock, patch

from alembic.config import Config
import psycopg
from psycopg import sql

from src.bot_storage.database import DatabaseError
from src.plugins.ai_chat.adapters.qq_official import identity_store
from src.plugins.ai_chat.adapters.qq_official.authority import OwnerAuthority
from src.plugins.ai_chat.adapters.qq_official.binding import BindingContext, BindingReducer, parse_binding_command
from src.plugins.ai_chat.adapters.qq_official.inbox import OfficialInboxStore
from src.plugins.ai_chat.adapters.qq_official.vm_factory import vm_sessions as VMSessions
from src.plugins.ai_chat.platform_types import AccountKey, ActorKey, EndpointKey
from src.qq_official.gateway import GatewayCheckpoint
from tests.postgres_fixture import postgres_for_test

from src.plugins.ai_chat.platform_delivery.lease import (
    DedicatedAccountLease, LeaseLost, LeaseRetryable, LeaseUnavailable, advisory_key_for, assert_epoch,
)


def migrate(database, method, revision):
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "migrations"))
    with patch.dict(os.environ, AI_POSTGRES_DSN=database.dsn, AI_POSTGRES_SCHEMA=database.schema):
        method(config, revision)


class _LeaseFixture(unittest.TestCase):
    def setUp(self):
        self.database = postgres_for_test(self)
        self.account = AccountKey("qq-official", "TEST_APP", "test")
        self.provision(self.account)

    @contextmanager
    def tx(self):
        connection = self.database.store_connection()
        cursor = connection.cursor()
        try:
            yield cursor
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()

    def provision(self, account, *, enabled=True, state="idle"):
        with self.tx() as cursor:
            cursor.execute("""INSERT INTO qq_official_accounts
                (account_key,platform,enabled,gateway_state,created_at,updated_at) VALUES (?,?,?,?,?,?)""",
                (account.key, account.platform, enabled, state, 100, 100))

    def lease(self, account=None, **kwargs):
        lease = DedicatedAccountLease(self.database.dsn, account or self.account,
                                      schema=self.database.schema, clock=lambda: 101, **kwargs)
        self.addCleanup(lease.close)
        return lease


class LeaseTests(_LeaseFixture):
    def test_pool_and_lease_set_server_tcp_timeouts(self):
        lease = self.lease()
        self.assertIsNotNone(lease.acquire())
        with self.database._pool.connection() as pooled:
            for name, connection in (("pool", pooled), ("lease", lease._connection)):
                with self.subTest(connection=name):
                    self.assertEqual(connection.execute("SHOW tcp_keepalives_idle").fetchone(), ("10",))
                    self.assertEqual(connection.execute("SHOW tcp_keepalives_interval").fetchone(), ("5",))
                    self.assertEqual(connection.execute("SHOW tcp_keepalives_count").fetchone(), ("3",))
                    self.assertEqual(connection.execute("SHOW tcp_user_timeout").fetchone(), ("15000",))

    def test_competition_release_and_epoch_increment_preserve_checkpoint(self):
        with self.tx() as cursor:
            cursor.execute("UPDATE qq_official_accounts SET session_id=?,durable_seq=7 WHERE account_key=?",
                           ("TEST_SESSION", self.account.key))
        first, second = self.lease(), self.lease()
        token = first.acquire()
        self.assertEqual(token.epoch, 1)
        self.assertIsNone(second.acquire())
        self.assertIs(first.acquire(), token)
        for _ in range(3):
            self.assertTrue(first.probe())
        with self.tx() as cursor:
            assert_epoch(cursor, token)
        first.close()
        with self.tx() as cursor, self.assertRaises(LeaseLost):
            assert_epoch(cursor, token)
        replacement = second.acquire()
        self.assertEqual(replacement.epoch, 2)
        with self.tx() as cursor:
            row = cursor.execute("SELECT session_id,durable_seq FROM qq_official_accounts WHERE account_key=?",
                                 (self.account.key,)).fetchone()
        self.assertEqual((row["session_id"], row["durable_seq"]), ("TEST_SESSION", 7))

    def test_account_and_environment_have_separate_locks(self):
        accounts = (self.account, replace(self.account, app_id="TEST_OTHER"), replace(self.account, environment="sandbox"))
        for account in accounts[1:]:
            self.provision(account)
        tokens = [self.lease(account).acquire() for account in accounts]
        self.assertEqual(len({token.advisory_key for token in tokens}), 3)
        for token in tokens:
            with self.tx() as cursor:
                assert_epoch(cursor, token)

    def test_same_account_in_another_schema_still_competes(self):
        other_schema = self.database.schema + "_other"

        def clean():
            with psycopg.connect(self.database.dsn) as connection:
                connection.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(other_schema)))

        self.addCleanup(clean)
        with psycopg.connect(self.database.dsn) as connection:
            connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(other_schema)))
            connection.execute(sql.SQL("CREATE TABLE {}.qq_official_accounts (LIKE {}.qq_official_accounts INCLUDING ALL)")
                               .format(sql.Identifier(other_schema), sql.Identifier(self.database.schema)))
            connection.execute(sql.SQL("""INSERT INTO {}.qq_official_accounts
                (account_key,platform,enabled,gateway_state,created_at,updated_at) VALUES (%s,%s,TRUE,'idle',100,100)""")
                .format(sql.Identifier(other_schema)), (self.account.key, self.account.platform))
        first = self.lease()
        second = DedicatedAccountLease(self.database.dsn, self.account, schema=other_schema)
        self.addCleanup(second.close)
        first.acquire()
        self.assertIsNone(second.acquire())
        first.close()
        self.assertIsNotNone(second.acquire())

    def test_disabled_missing_and_paused_accounts_cannot_acquire(self):
        for state, enabled in (("disabled", False), ("paused", True)):
            account = replace(self.account, app_id="TEST_" + state)
            self.provision(account, enabled=enabled, state=state)
            with self.assertRaisesRegex(LeaseUnavailable, "not enabled"):
                self.lease(account).acquire()
        with self.assertRaisesRegex(LeaseUnavailable, "not enabled"):
            self.lease(replace(self.account, app_id="TEST_ABSENT")).acquire()
        with self.tx() as cursor:
            rows = cursor.execute("SELECT fencing_epoch,holder_id FROM qq_official_accounts").fetchall()
            self.assertTrue(all(row["fencing_epoch"] == 0 and row["holder_id"] is None for row in rows))

    def test_copied_token_cannot_become_a_live_fence(self):
        token = self.lease().acquire()
        cursor = Mock()
        with self.assertRaises(LeaseLost):
            assert_epoch(cursor, replace(token))
        cursor.execute.assert_not_called()
        self.assertNotIn("TEST_APP", repr(token))
        self.assertNotIn(token.holder_id, repr(token))

    def test_backend_death_is_rejected_before_takeover_or_probe(self):
        first = self.lease()
        token = first.acquire()
        with psycopg.connect(self.database.dsn, autocommit=True) as admin:
            stopped = admin.execute("SELECT pg_terminate_backend(%s,1000)", (token.backend_pid,)).fetchone()[0]
        self.assertTrue(stopped)
        with self.tx() as cursor, self.assertRaises(LeaseLost):
            assert_epoch(cursor, token)
        self.assertFalse(first.probe())
        self.assertTrue(first.lost)
        with self.assertRaises(LeaseLost):
            first.acquire()
        replacement = self.lease().acquire()
        self.assertGreater(replacement.epoch, token.epoch)
        with self.tx() as cursor:
            assert_epoch(cursor, replacement)

    def test_explicit_unlock_is_loss_not_transparent_reacquisition(self):
        lease = self.lease()
        token = lease.acquire()
        lease._connection.execute("SELECT pg_advisory_unlock(%s)", (token.advisory_key,))
        with self.tx() as cursor, self.assertRaises(LeaseLost):
            assert_epoch(cursor, token)
        self.assertFalse(lease.probe())
        with self.assertRaises(LeaseLost):
            lease.acquire()

    def test_pause_invalidates_current_epoch_and_survives_close(self):
        lease = self.lease()
        token = lease.acquire()
        with self.tx() as cursor:
            cursor.execute("UPDATE qq_official_accounts SET gateway_state='paused',pause_reason='auth' WHERE account_key=?",
                           (self.account.key,))
        with self.tx() as cursor, self.assertRaises(LeaseLost):
            assert_epoch(cursor, token)
        lease.close()
        with self.tx() as cursor:
            row = cursor.execute("SELECT gateway_state,holder_id FROM qq_official_accounts WHERE account_key=?",
                                 (self.account.key,)).fetchone()
        self.assertEqual(row["gateway_state"], "paused")
        self.assertIsNone(row["holder_id"])
        with self.assertRaises(LeaseUnavailable):
            self.lease().acquire()

    def wait_for_block(self, monitor, reader_pid):
        deadline = monotonic() + 1
        while monotonic() < deadline:
            row = monitor.execute('SELECT query FROM pg_stat_activity WHERE %s=ANY(pg_blocking_pids(pid))',
                                  (reader_pid,)).fetchone()
            if row:
                return row[0]
            sleep(0.005)
        self.fail('writer did not wait for the active fence')

    def test_shared_fences_hold_epoch_until_last_commit(self):
        token = self.lease().acquire()
        successor = self.lease()
        with ThreadPoolExecutor(1) as pool, psycopg.connect(self.database.dsn, autocommit=True) as monitor:
            with self.tx() as first:
                first_pid = first.execute('SELECT pg_backend_pid()').fetchone()[0]
                assert_epoch(first, token)
                with self.tx() as second, self.tx() as third:
                    for cursor in (second, third):
                        cursor.execute("SET LOCAL lock_timeout = '150ms'")
                        assert_epoch(cursor, token)
                    monitor.execute("SET lock_timeout = '150ms'")
                    # A non-key UPDATE must block too (FOR KEY SHARE would be insufficient).
                    with self.assertRaises(psycopg.errors.LockNotAvailable):
                        monitor.execute(sql.SQL('UPDATE {}.qq_official_accounts SET fencing_epoch=fencing_epoch+1 WHERE account_key=%s')
                                        .format(sql.Identifier(self.database.schema)), (self.account.key,))
                    self.assertTrue(monitor.execute('SELECT pg_terminate_backend(%s,1000)', (token.backend_pid,)).fetchone()[0])
                    takeover = pool.submit(successor.acquire)
                self.wait_for_block(monitor, first_pid)
            replacement = takeover.result(timeout=2)
        self.assertEqual(replacement.epoch, token.epoch + 1)
        with self.tx() as cursor:
            with self.assertRaises(LeaseLost):
                assert_epoch(cursor, token, for_update=True)
            assert_epoch(cursor, replacement)

    def test_account_writers_wait_at_first_fence_then_commit(self):
        lease = self.lease()
        token = lease.acquire()
        authority = OwnerAuthority(account=self.account, owner_c2c_ids=('TEST_OWNER',))
        reducer = BindingReducer(b'TEST_PEPPER_' * 3, authority=authority, epoch_guard=assert_epoch)
        store = OfficialInboxStore(self.database, binding=reducer)
        self.addCleanup(store.close)

        store_transaction = store.transaction

        @contextmanager
        def tx():
            with store_transaction() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '2s'")
                yield cursor

        store.transaction = tx
        def run(operation, *args, **kwargs):
            with tx() as cursor:
                return operation(cursor, *args, **kwargs)

        private = EndpointKey(self.account, 'private', 'TEST_OWNER')
        group = EndpointKey(self.account, 'group', 'TEST_GROUP')
        with tx() as cursor:
            for endpoint in (private, group):
                cursor.execute('''INSERT INTO qq_official_endpoints(endpoint_key,account_key,kind,native_conversation_id,
                    canonical_scope_key,membership_state,created_at,updated_at) VALUES (?,?,?,?,?,'present',1,1)''',
                    (endpoint.key, self.account.key, endpoint.kind, endpoint.native_conversation_id, endpoint.scope.key))
        owner = BindingContext(private, ActorKey(self.account,'c2c_user','','TEST_OWNER'), 'TEST_PRIVATE_RECEIPT', 101)
        member = BindingContext(group, ActorKey(self.account,'group_member','TEST_GROUP','TEST_MEMBER'), 'TEST_GROUP_RECEIPT', 101)
        session = 'TEST_SESSION'
        frame = {'op':0,'s':0,'t':'READY','d':{'session_id':session,'user':{'id':'TEST_BOT'}}}
        with ThreadPoolExecutor(1) as pool, psycopg.connect(self.database.dsn, autocommit=True) as monitor:
            def behind_reader(operation, *args, lock='FOR UPDATE OF a', **kwargs):
                with self.tx() as reader:
                    assert_epoch(reader, token)
                    pid = reader.execute('SELECT pg_backend_pid()').fetchone()[0]
                    pending = pool.submit(operation, *args, **kwargs)
                    # Waiting at a later UPDATE means this writer could deadlock with another upgrading writer.
                    self.assertIn(lock, self.wait_for_block(monitor, pid))
                return pending.result(timeout=3)

            with self.tx() as reader:
                assert_epoch(reader, token)
                store.ensure_account(self.account)  # INSERT ... ON CONFLICT DO NOTHING
                self.assertTrue(lease.probe())
                self.assertFalse(store.unpause(self.account))  # advisory lock still owned
            def resume_after_disconnect():
                lease._connection.close()
                return store.unpause(self.account)
            self.assertTrue(behind_reader(resume_after_disconnect, lock='UPDATE qq_official_accounts'))
            lease = self.lease()
            token = lease.acquire()
            behind_reader(lease.close, lock='UPDATE ')
            self.assertFalse(lease.lost)
            lease = self.lease()
            token = lease.acquire()
            behind_reader(store.apply_configuration, token)
            behind_reader(store.accept, frame, token=token, session_id=session)
            behind_reader(store.checkpoint_callback, token, GatewayCheckpoint(session, 1))
            behind_reader(store.checkpoint_callback, token, None)
            behind_reader(run, identity_store.observe_ready, token, frame, 101)
            behind_reader(run, identity_store.observe_self_api, token, {'id':'TEST_BOT'}, 102)
            issued = behind_reader(run, reducer.apply, context=owner, command=parse_binding_command('/绑定群'), lease_token=token)
            consumed = behind_reader(run, reducer.consume_owner_code, context=member, code=issued.effect.code, lease_token=token)
            self.assertEqual(consumed.status, 'confirmed')
            issued = behind_reader(run, reducer.issue_owner_code, context=owner, lease_token=token)
            behind_reader(run, reducer.cancel_owner_code, account=self.account, code_hmac=issued.effect.code_hmac, lease_token=token)
            vm = VMSessions(tx, token, private_admission=store.admitted)
            boot = '00000000-0000-4000-8000-000000000001'
            issued = behind_reader(vm.issue, private, 's123456', boot, expected_route=(1,1))
            behind_reader(vm.resume, private, 's123456', {'boot_id':boot, 'token_hash':issued.source.token_hash}, expected_route=(1,1))
            behind_reader(vm.discard, issued.source)
            behind_reader(vm.revoke, private)
            behind_reader(vm.revoke_vm, 's123456')
            behind_reader(store.pause, token, 'test_pause')
        self.assertFalse(lease.probe())

    def test_connection_error_and_fence_errors_are_sanitized(self):
        leak = "password=SECRET_CREDENTIAL account=TEST_PRIVATE"
        with self.assertRaises(LeaseUnavailable) as error:
            self.lease(connect=Mock(side_effect=psycopg.OperationalError(leak))).acquire()
        self.assertNotIn(leak, str(error.exception))
        token = self.lease().acquire()
        cursor = Mock()
        cursor.execute.side_effect = RuntimeError(leak)
        with self.assertRaises(LeaseLost) as error:
            assert_epoch(cursor, token)
        self.assertNotIn(leak, str(error.exception))
        self.assertTrue(error.exception.__suppress_context__)

    def test_only_transient_database_failures_are_retryable(self):
        for error_type, retryable in (
            (psycopg.OperationalError, True), (psycopg.InterfaceError, True),
            (psycopg.errors.AdminShutdown, True), (psycopg.errors.ReadOnlySqlTransaction, True),
            (psycopg.errors.LockNotAvailable, True), (psycopg.errors.QueryCanceled, True),
            (psycopg.errors.InvalidPassword, False), (psycopg.errors.InvalidCatalogName, False),
            (psycopg.errors.UndefinedTable, False), (psycopg.errors.InsufficientPrivilege, False),
        ):
            with self.subTest(error=error_type.__name__):
                with self.assertRaises(LeaseUnavailable) as raised:
                    self.lease(connect=Mock(side_effect=error_type("TEST_SECRET_DSN"))).acquire()
                self.assertEqual(isinstance(raised.exception, LeaseRetryable), retryable)
                self.assertNotIn("TEST_SECRET_DSN", str(raised.exception))

    def test_full_account_suffix_affects_lock_and_invalid_inputs_reject(self):
        accounts = [replace(self.account, app_id="TEST_" + "a" * 310 + suffix) for suffix in ("A", "B")]
        self.assertNotEqual(advisory_key_for(accounts[0]), advisory_key_for(accounts[1]))
        for account in (replace(self.account, platform="onebot-v11"), replace(self.account, app_id="x" * 1024)):
            with self.assertRaises(LeaseUnavailable):
                advisory_key_for(account)


class LeaseMigrationTests(_LeaseFixture):
    # A separate fixture class permits empty migration round-trips without
    # touching the runtime lease tests' schema or any fixed full-suite schema.
    def test_ddl_rejects_cross_account_endpoint_and_empty_ids(self):
        endpoint = EndpointKey(self.account, "group", "TEST_GROUP")
        other = replace(self.account, app_id="TEST_OTHER")
        self.provision(other)
        with self.tx() as cursor:
            cursor.execute("""INSERT INTO qq_official_endpoints
                (endpoint_key,account_key,kind,native_conversation_id,canonical_scope_key,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?)""", (endpoint.key, self.account.key, "group", "TEST_GROUP", endpoint.scope.key, 100, 100))
        for account, native_id in ((other, "TEST_MSG"), (self.account, "")):
            with self.assertRaises(DatabaseError) as error, self.tx() as cursor:
                cursor.execute("""INSERT INTO qq_official_messages
                    (message_id,account_key,endpoint_key,native_message_id,direction,created_at)
                    VALUES (?,?,?,?,?,?)""", ("test-message", account.key, endpoint.key, native_id, "inbound", 100))
            self.assertIsInstance(error.exception.__cause__,
                psycopg.errors.ForeignKeyViolation if account == other else psycopg.errors.CheckViolation)

    def test_multiple_replies_can_share_reference_and_index_ambiguity_is_recordable(self):
        endpoint = EndpointKey(self.account, "group", "TEST_GROUP")
        with self.tx() as cursor:
            cursor.execute("""INSERT INTO qq_official_endpoints
                (endpoint_key,account_key,kind,native_conversation_id,canonical_scope_key,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?)""", (endpoint.key, self.account.key, "group", "TEST_GROUP", endpoint.scope.key, 100, 100))
            for msg in ("TEST_ONE", "TEST_TWO"):
                cursor.execute("""INSERT INTO qq_official_messages
                    (message_id,account_key,endpoint_key,native_message_id,direction,msg_idx,ref_msg_idx,created_at)
                    VALUES (?,?,?,?,?,?,?,?)""", (msg, self.account.key, endpoint.key, msg, "inbound", "same", "target", 100))
            cursor.execute("""INSERT INTO qq_official_message_indexes
                (endpoint_key,account_key,index_kind,index_value,native_message_id,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?)""", (endpoint.key, self.account.key, "msg_idx", "same", "TEST_ONE", 100, 100))
            cursor.execute("UPDATE qq_official_message_indexes SET ambiguous=TRUE WHERE endpoint_key=?", (endpoint.key,))
            self.assertEqual(cursor.execute("SELECT COUNT(*) AS n FROM qq_official_messages").fetchone()["n"], 2)
            self.assertTrue(cursor.execute("SELECT ambiguous FROM qq_official_message_indexes").fetchone()["ambiguous"])



if __name__ == "__main__":
    unittest.main()
