"""Shared inbox deduplication and ledger transactions on the existing tables."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import secrets
import time
import unicodedata

from src.bot_storage import StoreCursor
from src.plugins.ai_chat.conversation_scope import ConversationScope
from src.plugins.ai_chat.image_captions import ingest_captions
from src.plugins.ai_chat.ledger import MessageLedger
from src.plugins.ai_chat.platform_types import AccountKey, EndpointKey

from .attention import record_group_activity
from .lease import LeaseToken, assert_epoch
from .store import AccountEndpointStore, IngressError


def durable_key(namespace: str, *parts: str) -> str:
    encoded = json.dumps([namespace, *parts], ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def valid_identifier(value, limit: int = 256) -> bool:
    try:
        return (isinstance(value, str) and bool(value.strip())
                and len(value.encode("utf-8")) <= limit
                and not any(unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in value))
    except UnicodeError:
        return False


@dataclass(frozen=True)
class IngestResult:
    status: str
    reason_code: str = ""
    canonical_message_id: int | None = None
    echo_state: str = "unknown"
    reply_requested: bool = False
    endpoint_key: str = ""
    sender_actor_key: str = ""
    route_epoch: int = 0
    turn_text: str = ""
    conversation_control: dict | None = None
    conversation_generation: int = 0
    conversation_stopped: bool = False


@dataclass(frozen=True)
class Acceptance:
    disposition: str
    inbox_id: str | None = None
    reason: str = ""
    binding: object = field(default=None, repr=False)
    _native_admission: object = field(default=None, repr=False)
    _prepared: object = field(default=None, repr=False)
    ingested: IngestResult | None = field(default=None, repr=False)


def write_to_ledger(
    cursor: StoreCursor, *, inbox_id: str, account: AccountKey, endpoint: EndpointKey,
    endpoint_row, decoded, input_text: str, input_version: int,
    trigger_requested: bool, ledger: MessageLedger, now: int,
    ledger_values, record_index, control, allow_reply,
) -> IngestResult:
    scope_key = str(endpoint_row["canonical_scope_key"])
    reply_target, indexes, values = ledger_values(cursor, decoded, scope_key)
    recorded = ledger.record_message(
        ConversationScope.from_key(scope_key), native_message_id=decoded.native_message_id,
        sender_native_user_id=decoded.actor.native_user_id,
        occurred_at=decoded.occurred_at,
        reply_to_native_message_id=reply_target[0] if reply_target else None, actor=decoded.actor,
        source_endpoint=endpoint, **values, transaction_cursor=cursor,
    )
    ingest_captions(cursor, recorded, now)
    canonical = recorded.canonical_message_id
    cursor.execute("""INSERT INTO qq_official_messages
        (message_id,account_key,endpoint_key,native_message_id,canonical_message_id,
         direction,msg_idx,ref_msg_idx,inbox_id,created_at)
        VALUES (?,?,?,?,?,'inbound',?,?,?,?)""",
        (secrets.token_hex(16), account.key, endpoint.key, decoded.native_message_id, canonical,
         *indexes, inbox_id, now))
    record_index(cursor, decoded, canonical, now)
    cursor.execute("""UPDATE qq_official_inbound_events SET status='processed',reason_code=NULL,
        canonical_message_id=?,echo_state='not_echo',turn_text=?,turn_text_version=?,
        processed_at=?,updated_at=? WHERE inbox_id=? AND account_key=?""",
        (canonical, input_text, input_version, now, now, inbox_id, account.key))
    receipt, current = control(
        cursor, inbox_id=inbox_id, decoded=decoded, text=input_text, now=now,
    )
    command = input_text.lstrip().startswith(("/", "!"))
    # Quoting a member's message is not addressing the bot; only quoting the bot's own is.
    replies_to_bot = reply_target is not None and reply_target[1]
    reply = endpoint.kind == "private" or trigger_requested or decoded.mentions_bot or replies_to_bot
    reply = bool(receipt) or bool(reply and (not current["stopped"] or command))
    if reply and not allow_reply(cursor, endpoint, decoded, now):
        reply = False
    cursor.execute("UPDATE qq_official_inbound_events SET trigger_requested=? WHERE inbox_id=? AND account_key=?",
                   (reply, inbox_id, account.key))
    record_group_activity(cursor, endpoint, canonical, now, direct=reply or command or current['stopped'])
    return IngestResult(
        "processed", "", canonical, echo_state="not_echo", reply_requested=reply,
        endpoint_key=endpoint.key, sender_actor_key=decoded.actor.key,
        route_epoch=int(endpoint_row["route_epoch"]), turn_text=input_text,
        conversation_control=receipt, conversation_generation=int(current["stop_generation"]),
        conversation_stopped=bool(current["stopped"]),
    )


def record_pending_inbox(
    cursor: StoreCursor, *, inbox_id: str, lease_token: LeaseToken, ledger: MessageLedger,
    decode, prepare_input, write, epoch_guard=assert_epoch, admission=None, now: int | None = None,
) -> IngestResult:
    """Record a pending row; adapter callbacks join this cursor and transaction."""
    timestamp = int(time.time()) if now is None else now
    # A pending /stop, /start or /kill takes the exclusive account lock in control.
    epoch_guard(cursor, lease_token, for_update=True)
    account = AccountKey.parse(lease_token.account_key)
    row = cursor.execute("SELECT * FROM qq_official_inbound_events WHERE inbox_id=? AND account_key=?",
                         (inbox_id, account.key)).fetchone()
    if row is None:
        return IngestResult("missing", "inbox_not_found")
    if row["status"] != "pending":
        return IngestResult(str(row["status"]), str(row["reason_code"] or ""),
                            row["canonical_message_id"], str(row["echo_state"]), bool(row["trigger_requested"]))
    endpoint_row = cursor.execute("""SELECT * FROM qq_official_endpoints
        WHERE endpoint_key=? AND account_key=? FOR UPDATE""", (row["endpoint_key"], account.key)).fetchone()
    row = cursor.execute("""SELECT * FROM qq_official_inbound_events
        WHERE inbox_id=? AND account_key=? FOR UPDATE""", (inbox_id, account.key)).fetchone()
    if row["status"] != "pending":
        return IngestResult(str(row["status"]), str(row["reason_code"] or ""),
                            row["canonical_message_id"], str(row["echo_state"]), bool(row["trigger_requested"]))

    def finish(status="processed", reason="", canonical=None, echo="not_echo"):
        cursor.execute("""UPDATE qq_official_inbound_events SET status=?,reason_code=?,
            canonical_message_id=?,echo_state=?,processed_at=?,updated_at=? WHERE inbox_id=? AND account_key=?""",
            (status, reason or None, canonical, echo, timestamp, timestamp, inbox_id, account.key))
        return IngestResult(status, reason, canonical, echo)

    if endpoint_row is None:
        return finish("quarantined", "missing_endpoint")
    endpoint = EndpointKey.parse(str(row["endpoint_key"]))
    if (row["endpoint_generation"] != endpoint_row["generation"]
            or row["route_epoch"] != endpoint_row["route_epoch"]
            or endpoint_row["binding_state"] == "revoked" or endpoint_row["membership_state"] == "absent"
            or (endpoint.kind == "group" and (endpoint_row["binding_state"] != "active"
                                              or endpoint_row["membership_state"] != "present"))):
        return finish("revoked", "endpoint_no_longer_admitted")
    if row["payload_expires_at"] is not None and row["payload_expires_at"] <= timestamp:
        return finish("skipped", "payload_expired")
    decoded = decode(row, account)
    if isinstance(decoded, IngestResult):
        return finish(decoded.status, decoded.reason_code, echo=decoded.echo_state)
    payload, message = decoded
    existing = cursor.execute("""SELECT * FROM qq_official_messages
        WHERE account_key=? AND endpoint_key=? AND native_message_id=?""",
        (account.key, endpoint.key, message.native_message_id)).fetchone()
    if existing is not None and existing["direction"] == "outbound":
        return finish(reason="outbound_echo", echo="confirmed_self")
    if admission is None or admission(cursor, endpoint, message.actor) is not True:
        return finish("revoked", "policy_denied")
    if existing is not None:
        return finish(reason="duplicate_message", canonical=existing["canonical_message_id"])
    prepared_input = prepare_input(payload, endpoint)
    if prepared_input is None:
        cursor.execute("UPDATE qq_official_inbound_events SET payload_json=NULL WHERE inbox_id=?", (inbox_id,))
        return finish("quarantined", "input_sensitive_control")
    return write(
        cursor, inbox_id=inbox_id, account=account, endpoint=endpoint, endpoint_row=endpoint_row,
        decoded=message, input_text=prepared_input.input_text, input_version=prepared_input.version,
        trigger_requested=bool(row["trigger_requested"]), ledger=ledger, now=timestamp,
    )


def record_existing_inbox(cursor, *, inbox_id, record_pending) -> IngestResult:
    """Recover the accepted row without replacing its original payload or intent."""
    row = cursor.execute("""SELECT i.*,m.sender_actor_key FROM qq_official_inbound_events i
                        LEFT JOIN messages m USING(canonical_message_id) WHERE i.inbox_id=?""",
                        (inbox_id,)).fetchone()
    if row is not None and row["status"] == "pending":
        return record_pending(cursor, inbox_id=inbox_id)
    if row is not None:
        return IngestResult(
            str(row["status"]), str(row["reason_code"] or ""), row["canonical_message_id"],
            echo_state=str(row["echo_state"]), reply_requested=bool(row["trigger_requested"]),
            endpoint_key=str(row["endpoint_key"] or ""),
            sender_actor_key=str(row["sender_actor_key"] or ""),
            route_epoch=int(row["route_epoch"] or 0),
            turn_text=str(row["turn_text"] or ""),
            conversation_control=row["conversation_control"],
            conversation_generation=int(row["conversation_generation"] or 0),
            conversation_stopped=bool(row["conversation_stopped"]),
        )
    return IngestResult("missing", "inbox_not_found")


class InboxStore(AccountEndpointStore):
    @staticmethod
    def _aliases(account, endpoint, event_id, native_id):
        aliases = []
        if valid_identifier(event_id):
            aliases.append((durable_key("event", account.key, endpoint.key if endpoint else "", event_id),
                            "event", endpoint.key if endpoint else None, event_id))
        if endpoint is not None and valid_identifier(native_id):
            aliases.append((durable_key("message", account.key, endpoint.key, native_id),
                            "message", endpoint.key, native_id))
        return aliases

    def _duplicate(self, cursor, account, aliases, now, *, event_type, endpoint,
                   same_family, matches_actor, admission, require_source,
                   native_id=None, actor=None, trigger_requested=False):
        inbox_ids = set()
        for key, kind, alias_endpoint, native in aliases:
            row = cursor.execute("SELECT * FROM qq_official_inbound_dedup WHERE dedup_key=?", (key,)).fetchone()
            if row is not None:
                if (row["account_key"], row["key_kind"], row["endpoint_key"], row["native_id"]) != (account.key, kind, alias_endpoint, native):
                    raise IngressError("Official dedup identity conflict")
                inbox_ids.add(row["inbox_id"])
        if len(inbox_ids) > 1:
            return self._terminal(cursor, account, event_type, now, "conflicting_message_aliases")
        if not inbox_ids:
            return None
        inbox_id = inbox_ids.pop()
        original = cursor.execute("SELECT * FROM qq_official_inbound_events WHERE inbox_id=?", (inbox_id,)).fetchone()
        current_endpoint = endpoint.key if endpoint else None
        if not same_family(original["event_type"], event_type) or original["endpoint_key"] != current_endpoint or original["native_message_id"] != native_id:
            return self._terminal(cursor, account, event_type, now, "conflicting_message_aliases")
        if actor is not None and original["payload_json"] is not None:
            if not matches_actor(original, account, actor):
                return self._terminal(cursor, account, event_type, now, "conflicting_message_aliases")
        self._save_aliases(cursor, account, aliases, inbox_id, now)
        if (trigger_requested and not original["trigger_requested"] and actor is not None
                and original["echo_state"] == "not_echo" and original["payload_json"] is not None
                and original["payload_expires_at"] is not None and original["payload_expires_at"] > now
                and original["status"] in {"pending", "processed"}
                and (original["status"] == "pending" or original["canonical_message_id"] is not None)):
            target = cursor.execute("SELECT * FROM qq_official_endpoints WHERE endpoint_key=? FOR UPDATE",
                                    (endpoint.key,)).fetchone()
            if (target["generation"] == original["endpoint_generation"]
                    and target["route_epoch"] == original["route_epoch"]
                    and target["canonical_scope_key"] == endpoint.scope.key
                    and admission(cursor, endpoint, actor)):
                denied = require_source(cursor, inbox_id, endpoint, actor)
                if denied is not None:
                    return denied
                cursor.execute("UPDATE qq_official_inbound_events SET trigger_requested=TRUE,updated_at=? WHERE inbox_id=?",
                               (now, inbox_id))
                if original['status'] == 'processed':
                    record_group_activity(cursor, endpoint, original['canonical_message_id'], now, direct=True)
                return Acceptance("inbox", inbox_id, "new_at_event")
        return Acceptance("duplicate", inbox_id, "duplicate_message")

    @staticmethod
    def _save_aliases(cursor, account, aliases, inbox_id, now):
        for key, kind, endpoint, native in aliases:
            cursor.execute("""INSERT INTO qq_official_inbound_dedup
                (dedup_key,account_key,key_kind,endpoint_key,native_id,inbox_id,created_at)
                VALUES (?,?,?,?,?,?,?) ON CONFLICT(dedup_key) DO NOTHING""",
                (key, account.key, kind, endpoint, native, inbox_id, now))

    def _insert(self, cursor, account, event_type, now, *, endpoint=None, endpoint_row=None,
                native_id=None, event_id=None, status="pending", reason=None, payload=None, echo="unknown", trigger=False):
        inbox_id = secrets.token_hex(16)
        cursor.execute("""INSERT INTO qq_official_inbound_events
            (inbox_id,account_key,endpoint_key,endpoint_generation,route_epoch,event_type,native_message_id,event_id,
             payload_json,status,reason_code,echo_state,trigger_requested,received_at,payload_expires_at,created_at,updated_at,processed_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (inbox_id, account.key, endpoint.key if endpoint else None,
             endpoint_row["generation"] if endpoint else None, endpoint_row["route_epoch"] if endpoint else None,
             event_type, native_id, event_id, payload, status, reason, echo, trigger, now,
             now + self.payload_retention_seconds if payload is not None else None, now, now,
             None if status == "pending" else now))
        return inbox_id

    def _terminal(self, cursor, account, event_type, now, reason):
        inbox_id = self._insert(cursor, account, event_type, now, status="quarantined", reason=reason)
        return Acceptance("quarantined", inbox_id, reason)

    def purge_terminal_payloads(self, token, *, now: int | None = None) -> int:
        timestamp = int(self.clock()) if now is None else now
        with self.transaction() as cursor:
            self.epoch_guard(cursor, token)
            cursor.execute("""UPDATE qq_official_inbound_events SET payload_json=NULL,updated_at=?
                WHERE account_key=? AND payload_json IS NOT NULL AND payload_expires_at<=?
                  AND status<>'pending'""", (timestamp, token.account_key, timestamp))
            return max(cursor.rowcount, 0)
