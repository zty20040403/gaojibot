"""Official QQ gateway reception, deduplication, admission, and single-pass ledger write."""
from __future__ import annotations

from dataclasses import replace
from functools import partial
import json
import re
import time

from src.bot_storage import StoreCursor
from src.plugins.ai_chat.ledger import MessageLedger
from src.plugins.ai_chat.message_ir import MentionNode, MessageBody, TextNode, fallback_text
from src.plugins.ai_chat.platform_types import AccountKey, ActorKey, EndpointKey
from src.qq_official.events import EventParseError, LIFECYCLE_EVENTS, MESSAGE_EVENTS, parse_dispatch
from src.qq_official.gateway import GatewayCheckpoint

from . import peer_bots
from .authority import OwnerAuthority
from .binding import BindingCommand, BindingContext, BindingReducer
from .codec import DecodedMessage, RejectedMessage, decode_message
from ...application.conversation_control import ingest as ingest_control
from .input_normalization import normalize_input, retired_approval_input
from ...platform_delivery import inbox as shared_inbox
from ...platform_delivery.lease import LeaseToken, assert_epoch
from ...platform_delivery.store import IngressError


def _ledger_body(decoded: DecodedMessage) -> MessageBody:
    return MessageBody(tuple(
        TextNode(node.segment_index, fallback_text(node))
        if isinstance(node, MentionNode) and (node.raw_data.get("is_you") is True or node.raw_data.get("bot") is True)
        else node for node in decoded.body.nodes
    ))


def _reply_target(cursor: StoreCursor, decoded: DecodedMessage, scope_key: str) -> tuple[str, bool] | None:
    """The quoted message's native ID, and whether gaoji sent it."""
    reference = decoded.reference
    if reference.conflicting or reference.referenced_index is None:
        return None
    rows = cursor.execute("""SELECT i.native_message_id,i.canonical_message_id,i.ambiguous,
            m.canonical_message_id AS mapped_canonical,m.direction,
            c.native_message_id AS ledger_native,c.source_endpoint_key,v.scope_key
        FROM qq_official_message_indexes i JOIN qq_official_messages m
          ON m.endpoint_key=i.endpoint_key AND m.native_message_id=i.native_message_id
            AND m.account_key=i.account_key
        LEFT JOIN messages c ON c.canonical_message_id=i.canonical_message_id
        LEFT JOIN conversations v ON v.conversation_id=c.conversation_id
        WHERE i.account_key=? AND i.endpoint_key=? AND i.index_value=?
          AND i.index_kind IN ('msg_idx','ref_idx')""",
        (decoded.endpoint.account.key, decoded.endpoint.key, reference.referenced_index)).fetchall()
    targets = set()
    for row in rows:
        if row["ambiguous"] or row["canonical_message_id"] != row["mapped_canonical"]:
            return None
        if row["canonical_message_id"] is not None and (
            row["source_endpoint_key"] != decoded.endpoint.key
            or row["scope_key"] != scope_key
            or row["ledger_native"] != row["native_message_id"]
        ):
            return None
        targets.add((str(row["native_message_id"]), row["canonical_message_id"], row["direction"] == "outbound"))
    if len(targets) != 1:
        return None
    native, _canonical, from_bot = next(iter(targets))
    return native, from_bot


def _record_index(cursor: StoreCursor, decoded: DecodedMessage, canonical: int, now: int) -> None:
    native_index = decoded.reference.message_index
    if decoded.reference.conflicting or native_index is None:
        return
    cursor.execute("""INSERT INTO qq_official_message_indexes
        (endpoint_key,account_key,index_kind,index_value,native_message_id,
         canonical_message_id,ambiguous,created_at,updated_at)
        VALUES (?,?,'msg_idx',?,?,?,FALSE,?,?)
        ON CONFLICT(endpoint_key,index_kind,index_value) DO UPDATE SET
            ambiguous=qq_official_message_indexes.ambiguous
                OR qq_official_message_indexes.native_message_id<>EXCLUDED.native_message_id
                OR (qq_official_message_indexes.canonical_message_id IS NOT NULL
                    AND qq_official_message_indexes.canonical_message_id<>EXCLUDED.canonical_message_id),
            updated_at=EXCLUDED.updated_at""",
        (decoded.endpoint.key, decoded.endpoint.account.key, native_index, decoded.native_message_id,
         canonical, now, now))


def _ledger_values(cursor, decoded, scope_key):
    reply_target = _reply_target(cursor, decoded, scope_key)
    return reply_target, (decoded.reference.message_index, decoded.reference.referenced_index), {
        "sender_display": peer_bots.display(decoded), "body": _ledger_body(decoded),
        "raw_event": {"source": "qq-official", "message_type": decoded.evidence.message_type,
                      "reference_conflict": decoded.reference.conflicting,
                      "codec_warnings": list(decoded.evidence.warnings), "truncated": decoded.evidence.truncated,
                      "sender_is_bot": decoded.sender_is_bot},
    }


def _allow_reply(cursor, endpoint, decoded, now):
    return not (decoded.sender_is_bot and peer_bots.exchange_exhausted(cursor, endpoint.key, now))


def _write_to_ledger(
    cursor: StoreCursor, *, inbox_id: str, account: AccountKey, endpoint: EndpointKey,
    endpoint_row, decoded: DecodedMessage, input_text: str, input_version: int,
    trigger_requested: bool, ledger: MessageLedger, now: int, owner_authority=None,
) -> shared_inbox.IngestResult:
    return shared_inbox.write_to_ledger(
        cursor, inbox_id=inbox_id, account=account, endpoint=endpoint, endpoint_row=endpoint_row,
        decoded=decoded, input_text=input_text, input_version=input_version,
        trigger_requested=trigger_requested, ledger=ledger, now=now,
        ledger_values=_ledger_values, record_index=_record_index,
        control=partial(ingest_control, authority=owner_authority), allow_reply=_allow_reply,
    )


def _decode_pending(row, account):
    try:
        dispatch = parse_dispatch(row["payload_json"])
        decoded = decode_message(dispatch, account, row["received_at"])
    except (EventParseError, ValueError, TypeError):
        return shared_inbox.IngestResult("quarantined", "invalid_payload", echo_state="not_echo")
    if isinstance(decoded, RejectedMessage):
        return shared_inbox.IngestResult(
            "processed" if decoded.disposition == "bot_origin" else "quarantined",
            "bot_origin" if decoded.disposition == "bot_origin" else decoded.reason,
            echo_state="possible_self" if decoded.disposition == "bot_origin" else "not_echo")
    return dispatch, decoded


def _prepare_pending(dispatch, endpoint):
    prepared_input = normalize_input(dispatch)
    if prepared_input.kind != "message" or retired_approval_input(
            prepared_input, dispatch.message.content, private=endpoint.kind == "private"):
        return None
    return prepared_input


def record_pending_inbox(
    cursor: StoreCursor, *, inbox_id: str, lease_token: LeaseToken, ledger: MessageLedger,
    epoch_guard=assert_epoch, admission=None, now: int | None = None, owner_authority=None,
) -> shared_inbox.IngestResult:
    """Bind QQ decoding, privacy and evidence to the shared TxB on this cursor."""
    return shared_inbox.record_pending_inbox(
        cursor, inbox_id=inbox_id, lease_token=lease_token, ledger=ledger,
        epoch_guard=epoch_guard, admission=admission, now=now,
        decode=_decode_pending, prepare_input=_prepare_pending,
        write=partial(_write_to_ledger, owner_authority=owner_authority),
    )


def _same_event_family(first_type, event_type):
    return first_type == event_type or first_type in MESSAGE_EVENTS and event_type in MESSAGE_EVENTS


def _matches_actor(original, account, actor):
    first = decode_message(parse_dispatch(original["payload_json"]), account, original["received_at"])
    return isinstance(first, DecodedMessage) and first.actor == actor


class OfficialInboxStore(shared_inbox.InboxStore):
    def __init__(self, database, *, binding: BindingReducer, jobs=None,
                 authority: OwnerAuthority | None = None, private_policy: str = "owner_only",
                 private_allowed_openids: tuple[str, ...] = (), payload_retention_hours: int = 24,
                 ledger: MessageLedger | None = None, clock=time.time, epoch_guard=assert_epoch):
        if private_policy not in {"owner_only", "allowlist", "public"}:
            raise ValueError("Invalid official private admission policy")
        if not 1 <= payload_retention_hours <= 168:
            raise ValueError("Invalid official inbox retention")
        super().__init__(database, clock=clock, epoch_guard=epoch_guard)
        self.binding = binding
        self.authority = authority or binding.authority
        self.private_policy = private_policy
        self.private_allowed_openids = frozenset(private_allowed_openids)
        self.payload_retention_seconds = payload_retention_hours * 3600
        self.ledger = ledger
        self.source_authority = None

    def apply_configuration(self, token):
        if token.account_key != self.authority.account.key:
            raise ValueError('Owner configuration does not match the leased account')
        with self.transaction() as cursor:
            self.epoch_guard(cursor, token, for_update=True)
            self.authority.apply_trusted_config(cursor)

    def admitted(self, cursor, endpoint: EndpointKey, actor: ActorKey) -> bool:
        if not actor.matches_endpoint(endpoint) or actor.identity_kind == "bot":
            return False
        row = cursor.execute("SELECT * FROM qq_official_endpoints WHERE endpoint_key=? AND account_key=?",
                             (endpoint.key, endpoint.account.key)).fetchone()
        if row is None or row["binding_state"] == "revoked" or row["membership_state"] == "absent":
            return False
        if endpoint.kind == "group":
            return row["binding_state"] == "active" and row["membership_state"] == "present"
        if self.private_policy == "public":
            return True
        if self.authority.owner_for_actor(cursor, endpoint, actor) is not None:
            return True
        return self.private_policy == "allowlist" and actor.native_user_id in self.private_allowed_openids

    def checkpoint(self, token) -> GatewayCheckpoint | None:
        with self.transaction() as cursor:
            self.epoch_guard(cursor, token)
            row = cursor.execute("SELECT session_id,durable_seq FROM qq_official_accounts WHERE account_key=?",
                                 (token.account_key,)).fetchone()
            return GatewayCheckpoint(row["session_id"], int(row["durable_seq"])) if row["session_id"] else None

    def checkpoint_callback(self, token, checkpoint: GatewayCheckpoint | None):
        with self.transaction() as cursor:
            self.epoch_guard(cursor, token, for_update=True)
            if checkpoint is None:
                previous = cursor.execute("SELECT session_id FROM qq_official_accounts WHERE account_key=?",
                                          (token.account_key,)).fetchone()
                if previous["session_id"] is None:
                    return
                cursor.execute("""UPDATE qq_official_accounts SET session_id=NULL,durable_seq=NULL,
                    gateway_state='connecting',updated_at=? WHERE account_key=?""",
                    (int(self.clock()), token.account_key))
                return
            row = cursor.execute("SELECT session_id,durable_seq FROM qq_official_accounts WHERE account_key=?",
                                 (token.account_key,)).fetchone()
            if row["session_id"] != checkpoint.session_id:
                raise IngressError("Official checkpoint session changed")
            cursor.execute("""UPDATE qq_official_accounts SET durable_seq=GREATEST(durable_seq,?),updated_at=?
                WHERE account_key=?""", (checkpoint.seq, int(self.clock()), token.account_key))

    def pause(self, token, reason: str):
        if not re.fullmatch(r"[a-z0-9_]{1,80}", reason):
            raise ValueError("Invalid official pause reason")
        with self.transaction() as cursor:
            self.epoch_guard(cursor, token, for_update=True)
            cursor.execute("""UPDATE qq_official_accounts SET gateway_state='paused',pause_reason=?,updated_at=?
                WHERE account_key=?""", (reason, int(self.clock()), token.account_key))

    def accept(self, frame: dict, *, token, session_id: str, received_at: int | None = None,
               ledger: MessageLedger | None = None) -> shared_inbox.Acceptance:
        account = AccountKey.parse(token.account_key)
        active_ledger = ledger if ledger is not None else self.ledger
        now = int(self.clock()) if received_at is None else received_at
        if (not isinstance(frame, dict) or frame.get("op") != 0 or type(frame.get("s")) is not int
                or not 0 <= frame["s"] < 2**63 or not shared_inbox.valid_identifier(session_id, 512)
                or type(now) is not int or not 0 <= now < 2**63 - self.payload_retention_seconds):
            raise IngressError("Invalid official dispatch sequence envelope")
        seq = frame["s"]
        supplied_type = frame.get("t")
        event_type = supplied_type if isinstance(supplied_type, str) and re.fullmatch(r"[A-Z0-9_]{1,128}", supplied_type) else "UNKNOWN"
        try:
            dispatch = parse_dispatch(frame)
        except (EventParseError, ValueError, TypeError, RecursionError):
            dispatch = None
        with self.transaction() as cursor:
            self.epoch_guard(cursor, token, for_update=True)
            state = cursor.execute("SELECT session_id,durable_seq FROM qq_official_accounts WHERE account_key=?",
                                   (account.key,)).fetchone()
            if event_type == "READY":
                if state["session_id"] not in {None, session_id} or dispatch is None or dispatch.data.get("session_id") != session_id:
                    raise IngressError("Official READY does not match checkpoint session")
            elif state["session_id"] != session_id:
                raise IngressError("Official dispatch does not match checkpoint session")
            existing = cursor.execute("""SELECT * FROM qq_official_gateway_receipts
                WHERE account_key=? AND session_id=? AND seq=?""", (account.key, session_id, seq)).fetchone()
            if existing is not None:
                if existing["event_type"] != event_type:
                    raise IngressError("Official sequence identity conflict")
                return shared_inbox.Acceptance("duplicate", existing["inbox_id"], "duplicate_sequence")
            previous = state["durable_seq"] if state["session_id"] == session_id else None
            if previous is not None and seq != previous + 1:
                raise IngressError("Official sequence is not contiguous")
            if previous is None and event_type != "READY":
                raise IngressError("Official session requires READY")
            if dispatch is None or event_type == "UNKNOWN":
                result = self._terminal(cursor, account, event_type, now, "invalid_payload")
            elif event_type in MESSAGE_EVENTS:
                result = self._message(cursor, account, dispatch, now, token)
            elif event_type in LIFECYCLE_EVENTS:
                result = self._lifecycle(cursor, account, dispatch, now)
            else:
                result = shared_inbox.Acceptance("control" if event_type in {"READY", "RESUMED"} else "skipped", reason="control_event")
            cursor.execute("""INSERT INTO qq_official_gateway_receipts
                (account_key,session_id,seq,event_type,disposition,inbox_id,received_at) VALUES (?,?,?,?,?,?,?)""",
                (account.key, session_id, seq, event_type, result.disposition, result.inbox_id, now))
            if result._native_admission is not None:
                self.source_authority.record(cursor, token=token, proof=result._native_admission,
                    inbox_id=result.inbox_id, session_id=session_id, seq=seq)
                result = replace(result, _native_admission=None)
            prepared = result._prepared
            if result._prepared is not None:
                result = replace(result, _prepared=None)
            if active_ledger is not None and result.disposition == "inbox":
                if prepared is not None:
                    decoded, endpoint, endpoint_row, prepared_input = prepared
                    ingested = _write_to_ledger(
                        cursor, inbox_id=result.inbox_id, account=account, endpoint=endpoint,
                        endpoint_row=endpoint_row, decoded=decoded, input_text=prepared_input.input_text,
                        input_version=prepared_input.version, trigger_requested=decoded.mentions_bot,
                        ledger=active_ledger, now=now, owner_authority=self.authority,
                    )
                else:
                    ingested = shared_inbox.record_existing_inbox(
                        cursor, inbox_id=result.inbox_id,
                        record_pending=partial(record_pending_inbox, lease_token=token, ledger=active_ledger,
                            epoch_guard=self.epoch_guard, admission=self.admitted, now=now,
                            owner_authority=self.authority),
                    )
                result = replace(result, ingested=ingested)
            cursor.execute("""UPDATE qq_official_accounts SET session_id=?,durable_seq=?,gateway_state='active',updated_at=?
                WHERE account_key=?""", (session_id, seq, now, account.key))
            return result

    def _require_source(self, cursor, inbox_id, endpoint, actor):
        if self.source_authority is not None:
            from ...execution_control import MigrationDenied
            try:
                self.source_authority.require_inbox(cursor, inbox_id, endpoint=endpoint,
                                                    actor=actor, operation="ingest")
            except MigrationDenied:
                return shared_inbox.Acceptance("duplicate", inbox_id, "migration_route_unavailable")

    def _message(self, cursor, account, dispatch, now, token):
        decoded = decode_message(dispatch, account, now)
        endpoint = decoded.endpoint
        endpoint_row = self._endpoint(cursor, endpoint, now) if endpoint is not None else None
        native_id, event_id = decoded.native_message_id, decoded.event_id
        aliases = self._aliases(account, endpoint, event_id, native_id)
        duplicate = self._duplicate(
            cursor, account, aliases, now, event_type=dispatch.event_type, endpoint=endpoint, native_id=native_id,
            actor=decoded.actor if isinstance(decoded, DecodedMessage) else None,
            trigger_requested=decoded.mentions_bot if isinstance(decoded, DecodedMessage) else False,
            same_family=_same_event_family, matches_actor=_matches_actor,
            admission=self.admitted, require_source=self._require_source,
        )
        if duplicate is not None:
            return duplicate
        if isinstance(decoded, DecodedMessage):
            endpoint_row = self.restore_membership(cursor, endpoint, endpoint_row, now, self._rejoin_endpoint)
        native_admission = None
        if isinstance(decoded, DecodedMessage) and self.source_authority is not None:
            from ...execution_control import MigrationDenied
            try:
                native_admission = self.source_authority.admit(cursor, token=token, decoded=decoded, received_at=now)
            except MigrationDenied:
                result = self._terminal(cursor, account, dispatch.event_type, now, "migration_route_unavailable")
                self._save_aliases(cursor, account, aliases, result.inbox_id, now)
                return result
        decision = None
        payload = None
        prepared = None
        status, reason, echo = "skipped", "not_admitted", "not_echo"
        if not isinstance(decoded, DecodedMessage):
            if decoded.disposition == "bot_origin":
                status, reason, echo = "skipped", "bot_origin", "possible_self"
            else:
                status, reason = "quarantined", decoded.reason
        else:
            sent = cursor.execute("""SELECT 1 FROM qq_official_messages
                WHERE account_key=? AND endpoint_key=? AND native_message_id=? AND direction='outbound'""",
                (account.key, endpoint.key, native_id)).fetchone()
            prepared_input = normalize_input(dispatch)
            command = prepared_input.command
            if (command is None and endpoint.kind == 'group' and prepared_input.kind == 'message'
                    and re.fullmatch(r'[0-9]{6}', prepared_input.input_text.strip())
                    and cursor.execute('SELECT 1 FROM qq_official_accounts WHERE account_key=? AND owner_link_code_hmac IS NOT NULL',
                                       (account.key,)).fetchone() is not None):
                command = BindingCommand('owner_entry', code=prepared_input.input_text.strip())
            if sent is not None:
                reason, echo = "self_echo", "confirmed_self"
            elif '/admin-bind' in dispatch.message.content.lower():
                status, reason = "quarantined", "input_sensitive_identity"
            elif prepared_input.kind == "quarantine":
                status, reason = "quarantined", prepared_input.reason
            elif command is not None:
                decision = self.binding.apply(
                    cursor,
                    context=BindingContext(endpoint, decoded.actor,
                        shared_inbox.durable_key("binding-receipt", account.key, str(dispatch.seq), event_id or "", native_id),
                        now, native_id),
                    command=command, lease_token=token,
                )
                status, reason = "processed", "binding_control"
                endpoint_row = cursor.execute("SELECT * FROM qq_official_endpoints WHERE endpoint_key=?",
                                              (endpoint.key,)).fetchone()
            elif admin_input := retired_approval_input(prepared_input, dispatch.message.content,
                                                       private=endpoint.kind == 'private'):
                status, reason = (('processed', 'admin_control_unavailable') if admin_input == 'control'
                                  else ('quarantined', 'input_sensitive_approval'))
            elif self.admitted(cursor, endpoint, decoded.actor):
                payload = json.dumps({"op": 0, "t": dispatch.event_type, "s": dispatch.seq,
                                      "id": dispatch.event_id, "d": dispatch.data},
                                     ensure_ascii=False, separators=(",", ":"))
                if len(payload.encode()) > 262144:
                    status, reason, payload = "quarantined", "payload_storage_limit", None
                else:
                    status, reason = "pending", None
                    prepared = (decoded, endpoint, endpoint_row, prepared_input)
        inbox_id = self._insert(
            cursor, account, dispatch.event_type, now, endpoint=endpoint, endpoint_row=endpoint_row,
            native_id=native_id, event_id=event_id, status=status, reason=reason, payload=payload, echo=echo,
            trigger=isinstance(decoded, DecodedMessage) and decoded.mentions_bot and status == "pending",
        )
        if decision is not None:
            cursor.execute("""UPDATE qq_official_inbound_events
                SET control_actor_key=?,control_action=?,control_decision_code=? WHERE inbox_id=?""",
                (decoded.actor.key, command.action, decision.status, inbox_id))
        self._save_aliases(cursor, account, aliases, inbox_id, now)
        disposition = ("inbox" if status == "pending" else "quarantined" if status == "quarantined"
                       else "control" if decision or reason == "admin_control_unavailable" else "skipped")
        return shared_inbox.Acceptance(disposition, inbox_id, reason or "", decision,
                          native_admission, prepared)

    def _lifecycle(self, cursor, account, dispatch, now):
        body = dispatch.data
        if dispatch.event_id is not None and not shared_inbox.valid_identifier(dispatch.event_id):
            return self._terminal(cursor, account, dispatch.event_type, now, "invalid_lifecycle_identity")
        group = dispatch.event_type.startswith("GROUP_")
        native = body.get("group_openid") if group else body.get("openid") or body.get("user_openid")
        if not shared_inbox.valid_identifier(native):
            return self._terminal(cursor, account, dispatch.event_type, now, "invalid_lifecycle_endpoint")
        endpoint = EndpointKey(account, "group" if group else "private", native)
        if len(endpoint.key.encode()) > 1000:
            return self._terminal(cursor, account, dispatch.event_type, now, "invalid_lifecycle_endpoint")
        row = self._endpoint(cursor, endpoint, now)
        aliases = self._aliases(account, endpoint, dispatch.event_id, None)
        duplicate = self._duplicate(
            cursor, account, aliases, now, event_type=dispatch.event_type, endpoint=endpoint,
            same_family=_same_event_family, matches_actor=_matches_actor,
            admission=self.admitted, require_source=self._require_source,
        )
        if duplicate is not None:
            return duplicate
        if dispatch.event_type in {"GROUP_ADD_ROBOT", "GROUP_DEL_ROBOT"}:
            removed = dispatch.event_type == "GROUP_DEL_ROBOT"
            if not self.change_membership(cursor, endpoint, row, now, removed, self._transition_endpoint):
                inbox_id = self._insert(cursor, account, dispatch.event_type, now, endpoint=endpoint, endpoint_row=row,
                                        event_id=dispatch.event_id, status="processed", reason="lifecycle_no_change")
                self._save_aliases(cursor, account, aliases, inbox_id, now)
                return shared_inbox.Acceptance("control", inbox_id, "lifecycle_no_change")
        elif dispatch.event_type.endswith("_MSG_REJECT"):
            cursor.execute("""UPDATE qq_official_endpoints SET proactive_state='denied',proactive_probe_attempt_id=NULL,proactive_probe_at=NULL,
                updated_at=? WHERE endpoint_key=?""", (now, endpoint.key))
        elif dispatch.event_type.endswith("_MSG_RECEIVE"):
            cursor.execute("""UPDATE qq_official_endpoints SET proactive_state='allowed',proactive_probe_attempt_id=NULL,proactive_probe_at=NULL,
                updated_at=? WHERE endpoint_key=?""", (now, endpoint.key))
        inbox_id = self._insert(cursor, account, dispatch.event_type, now, endpoint=endpoint, endpoint_row=row,
                                event_id=dispatch.event_id if shared_inbox.valid_identifier(dispatch.event_id) else None,
                                status="processed", reason="lifecycle_control")
        self._save_aliases(cursor, account, aliases, inbox_id, now)
        return shared_inbox.Acceptance("control", inbox_id, "lifecycle_control")

    def _rejoin_endpoint(self, cursor, endpoint, now):
        cursor.execute("""UPDATE qq_official_endpoints SET generation=generation+1,route_epoch=route_epoch+1,
                    capability_revision=capability_revision+1,proactive_state='unknown',updated_at=? WHERE endpoint_key=?""",
                    (now, endpoint.key))
        self._retire_evidence(cursor, endpoint.account.key, now, endpoint_key=endpoint.key)

    def _transition_endpoint(self, cursor, endpoint, binding_state, membership_state, now):
        cursor.execute("""UPDATE qq_official_endpoints SET generation=generation+1,route_epoch=route_epoch+1,
                capability_revision=capability_revision+1,binding_state=?,membership_state=?,proactive_state='unknown',updated_at=?
                WHERE endpoint_key=?""", (binding_state, membership_state, now, endpoint.key))
        self._retire_evidence(cursor, endpoint.account.key, now, endpoint_key=endpoint.key)

    @staticmethod
    def _retire_evidence(cursor, account_key, now, *, endpoint_key=None):
        clause = "account_key=?" + (" AND endpoint_key=?" if endpoint_key is not None else "")
        params = (account_key, endpoint_key) if endpoint_key is not None else (account_key,)
        cursor.execute(f"""UPDATE qq_official_owner_actor_links SET state='revoked',revision=revision+1,updated_at=?
            WHERE {clause} AND state='active'""", (now, *params))
