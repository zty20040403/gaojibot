"""Account and physical endpoint storage on the existing delivery tables."""
from contextlib import contextmanager
import threading
import time

from src.bot_storage import open_store_connection
from src.plugins.ai_chat.platform_types import AccountKey, EndpointKey

from .lease import advisory_key_for, assert_epoch


class IngressError(RuntimeError):
    """Fixed transport/invariant diagnostic; never contains payload or identity."""


class AccountEndpointStore:
    def __init__(self, database, *, clock=time.time, epoch_guard=assert_epoch):
        self.database = database
        self.path, self._connection = open_store_connection(database)
        self.clock, self.epoch_guard = clock, epoch_guard
        self._lock = threading.RLock()

    def close(self):
        with self._lock:
            self._connection.close()

    @contextmanager
    def transaction(self):
        with self._lock:
            cursor = self._connection.cursor()
            try:
                cursor.execute("BEGIN")
                yield cursor
            except BaseException:
                self._connection.rollback()
                raise
            else:
                self._connection.commit()
            finally:
                cursor.close()

    def ensure_account(self, account: AccountKey):
        if account.platform == "onebot-v11" or len(account.key.encode()) > 512:
            raise ValueError("Invalid official account configuration")
        now = int(self.clock())
        with self.transaction() as cursor:
            cursor.execute("""INSERT INTO qq_official_accounts
                (account_key,platform,enabled,gateway_state,created_at,updated_at)
                VALUES (?,?,TRUE,'idle',?,?) ON CONFLICT(account_key) DO NOTHING""",
                (account.key, account.platform, now, now))
            row = cursor.execute("SELECT platform FROM qq_official_accounts WHERE account_key=?",
                                 (account.key,)).fetchone()
            if row['platform'] != account.platform:
                raise IngressError("Account platform identity conflict")

    def unpause(self, account):
        with self.transaction() as cursor:
            # A lost session can leave stale holder columns. The advisory lock proves no live owner exists.
            locked = cursor.execute('SELECT pg_try_advisory_xact_lock(?)', (advisory_key_for(account),)).fetchone()[0]
            if not locked:
                return False
            cursor.execute("""UPDATE qq_official_accounts SET gateway_state='idle',pause_reason=NULL,
                holder_id=NULL,lock_backend_pid=NULL,config_revision=config_revision+1,updated_at=?
                WHERE account_key=? AND enabled=TRUE""", (int(self.clock()), account.key))
            return cursor.rowcount == 1

    def _endpoint(self, cursor, endpoint: EndpointKey, now: int):
        cursor.execute("""INSERT INTO qq_official_endpoints
            (endpoint_key,account_key,kind,native_conversation_id,canonical_scope_key,membership_state,created_at,updated_at)
            VALUES (?,?,?,?,?,'present',?,?) ON CONFLICT(endpoint_key) DO NOTHING""",
            (endpoint.key, endpoint.account.key, endpoint.kind, endpoint.native_conversation_id, endpoint.scope.key, now, now))
        row = cursor.execute("SELECT * FROM qq_official_endpoints WHERE endpoint_key=? FOR UPDATE", (endpoint.key,)).fetchone()
        if row["account_key"] != endpoint.account.key or row["kind"] != endpoint.kind or row["native_conversation_id"] != endpoint.native_conversation_id:
            raise IngressError("Official endpoint identity conflict")
        return row

    def restore_membership(self, cursor, endpoint, row, now, rejoin):
        if row["membership_state"] != "present":
            if row["membership_state"] == "absent":
                rejoin(cursor, endpoint, now)
            cursor.execute("UPDATE qq_official_endpoints SET membership_state='present',updated_at=? WHERE endpoint_key=?",
                           (now, endpoint.key))
            row = cursor.execute("SELECT * FROM qq_official_endpoints WHERE endpoint_key=?",
                                  (endpoint.key,)).fetchone()
        return row

    def change_membership(self, cursor, endpoint, row, now, removed, transition):
        desired_membership = "absent" if removed else "present"
        if row["membership_state"] == desired_membership:
            return False
        binding_state = "revoked" if removed or row["binding_state"] != "unbound" else "unbound"
        transition(cursor, endpoint, binding_state, desired_membership, now)
        return True


def activate_route(cursor, endpoint, now):
    cursor.execute("""UPDATE qq_official_endpoints SET binding_state='active',
            route_epoch=route_epoch+1,updated_at=? WHERE endpoint_key=?""", (now, endpoint.key))
