"""Shared outbox transactions on deliveries, delivery_attempts and delivery_receipts.

The adapter subclass supplies wire preparation, native receipt parsing and the
platform effects of an accepted send; this module owns ordering, attempt rows,
receipt settlement and restart recovery.
"""
from __future__ import annotations

import json
import secrets
import time

from src.plugins.ai_chat.conversation_scope import ConversationScope
from src.plugins.ai_chat.message_ir import MessageBody, body_from_json, body_to_json
from src.plugins.ai_chat.platform_types import ActorKey, EndpointKey

from ..delivery_types import OutboxInvariantError, SendOutcome, digest, stable_json
from .lease import assert_epoch


ENDPOINT_HEAD = """NOT EXISTS (
    SELECT 1 FROM deliveries prior WHERE prior.account_key=d.account_key
    AND prior.endpoint_key=d.endpoint_key AND prior.delivery_id<d.delivery_id
    AND (prior.status='sending' OR (prior.status='pending' AND prior.expires_at>?)))"""


def native_id(value):
    if not isinstance(value, str) or not value:
        raise OutboxInvariantError("invalid_receipt_identifier")
    return value


def stored_body(delivery):
    try:
        encoded = json.loads(delivery["body_json"])
        body = body_from_json(delivery["body_json"])
        if json.loads(body_to_json(body)) != encoded:
            raise ValueError
    except (TypeError, ValueError):
        raise OutboxInvariantError("invalid_delivery_body") from None
    return body


class OutboxStore:
    def __init__(self, deliveries, *, clock=time.time):
        self.deliveries, self.clock = deliveries, clock

    # Adapter hooks used while a receipt is applied to the ledger.
    def _projection(self, cursor, delivery) -> tuple[MessageBody, dict]:
        """Body and raw-event metadata recorded for the accepted send."""
        raise NotImplementedError

    def _reply_target(self, cursor, attempt, delivery, endpoint) -> tuple[str | None, str | None]:
        """Native reply target and the platform's quoted index, both verified."""
        raise NotImplementedError

    def _receipt_effects(self, cursor, *, token, endpoint, attempt, receipt, canonical, now) -> None:
        """Platform state changed by an accepted send."""
        raise NotImplementedError

    def begin_attempt(self, cursor, delivery_id, *, token, expected_attempts, fields, now):
        assert_epoch(cursor, token)
        row = cursor.execute("SELECT * FROM deliveries WHERE delivery_id=? AND account_key=? FOR UPDATE",
            (delivery_id, token.account_key)).fetchone()
        if row is None or row["status"] != "pending" or row["attempts"] != expected_attempts:
            return None
        fields = dict(delivery_id=delivery_id, attempt=row["attempts"] + 1,
            state="dispatched", detail="", started_at=now, dispatched_at=now,
            acceptance="unknown", **fields)
        attempt = cursor.execute("INSERT INTO delivery_attempts (" + ",".join(fields)
            + ") VALUES (" + ",".join("?" for _ in fields) + ") RETURNING attempt_id", tuple(fields.values())).fetchone()
        cursor.execute("""UPDATE deliveries SET status='sending',attempts=?,lease_until=?,claim_epoch=?,
            current_attempt_id=?,wait_reason=NULL,last_error='',updated_at=? WHERE delivery_id=?""",
            (fields["attempt"], fields["send_by_at"], token.epoch, attempt["attempt_id"], now, delivery_id))
        return cursor.execute("SELECT * FROM deliveries WHERE delivery_id=?", (delivery_id,)).fetchone()

    def list_due(self, token, *, limit=100):
        now = int(self.clock())
        with self.deliveries.transaction() as cursor:
            assert_epoch(cursor, token)
            cursor.execute("""UPDATE deliveries SET status='failed',wait_reason='delivery_expired',updated_at=?
                WHERE account_key=? AND status='pending' AND expires_at<=?""", (now, token.account_key, now))
            rows = cursor.execute(f"""SELECT d.delivery_id FROM deliveries d WHERE d.account_key=?
                AND d.status='pending' AND d.next_attempt_at<=? AND {ENDPOINT_HEAD}
                ORDER BY d.delivery_id LIMIT ?""", (token.account_key, now, now, limit)).fetchall()
        return tuple(row["delivery_id"] for row in rows)

    def get(self, token, delivery_id):
        with self.deliveries.transaction() as cursor:
            return cursor.execute("SELECT * FROM deliveries WHERE delivery_id=? AND account_key=?",
                (delivery_id, token.account_key)).fetchone()

    def dispatch_row(self, token, delivery_id):
        now = int(self.clock())
        with self.deliveries.transaction() as cursor:
            assert_epoch(cursor, token)
            return cursor.execute(f"""SELECT d.*, (d.expires_at<=? OR
                (d.next_attempt_at<=? AND {ENDPOINT_HEAD})) AS dispatchable
                FROM deliveries d WHERE d.delivery_id=? AND d.account_key=?""",
                (now, now, now, delivery_id, token.account_key)).fetchone()

    def _finish(self, cursor, token, row, status, reason, now):
        cursor.execute("UPDATE deliveries SET status=?,wait_reason=?,last_error=?,lease_until=NULL,updated_at=? WHERE delivery_id=?",
            (status, reason or None, "" if row["payload_mode"] == "ephemeral" else reason, now, row["delivery_id"]))
        return SendOutcome(status, reason, row["delivery_id"])

    def fail(self, token, delivery_id, reason, *, reservation=None, error=None, retry=False, plain=False):
        now = int(self.clock())
        unknown = error is not None and error.accepted is not False
        with self.deliveries.transaction() as cursor:
            assert_epoch(cursor, token)
            row = cursor.execute("SELECT * FROM deliveries WHERE delivery_id=? AND account_key=? FOR UPDATE",
                (delivery_id, token.account_key)).fetchone()
            if reservation is not None:
                cursor.execute("""UPDATE delivery_attempts SET state=?,acceptance=?,finished_at=?,failure_category=?,
                    failure_stage=?,http_status=?,platform_code=? WHERE attempt_id=?""",
                    ("ambiguous" if unknown else "confirmed_unaccepted", "unknown" if unknown else "confirmed_no",
                     now, reason, error.stage if error else None, error.status if error else None,
                     error.code if error else None, reservation.attempt_id))
            if plain:
                cursor.execute("UPDATE deliveries SET variant='plain_fallback',format_fallback_used=TRUE WHERE delivery_id=?", (delivery_id,))
            return self._finish(cursor, token, row, "ambiguous" if unknown else "pending" if retry else "failed", reason, now)

    def settle_send_error(self, token, delivery_id):
        now = int(self.clock())
        with self.deliveries.transaction() as cursor:
            assert_epoch(cursor, token)
            row = cursor.execute("SELECT * FROM deliveries WHERE delivery_id=? AND account_key=? FOR UPDATE",
                (delivery_id, token.account_key)).fetchone()
            if row['status'] == 'pending':
                self._finish(cursor, token, row, 'failed', 'sender_error', now)
            elif row['status'] == 'sending':
                cursor.execute("""UPDATE delivery_attempts a SET state='ambiguous',acceptance='unknown',
                    finished_at=?,failure_category='sender_error' WHERE a.attempt_id=?
                    AND a.state IN ('reserved','dispatched') AND NOT EXISTS (
                        SELECT 1 FROM delivery_receipts r WHERE r.attempt_id=a.attempt_id)""",
                    (now, row['current_attempt_id']))
                if cursor.rowcount:
                    self._finish(cursor, token, row, 'ambiguous', 'possibly_not_sent', now)

    def record_receipt(self, reservation, native, ref=None):
        native = native_id(native)
        receipt_id = secrets.token_hex(16)
        endpoint = reservation.endpoint
        with self.deliveries.transaction() as cursor:
            cursor.execute("""INSERT INTO delivery_receipts
                (receipt_id,attempt_id,account_key,endpoint_key,kind,native_message_id,ref_idx,receipt_digest,observed_at)
                VALUES (?,?,?,?,'response',?,?,?,?) ON CONFLICT(attempt_id,kind,native_message_id) DO NOTHING""",
                (receipt_id, reservation.attempt_id, endpoint.account.key, endpoint.key, native, ref,
                 digest(stable_json([reservation.attempt_id, native, ref])), int(self.clock())))
            return cursor.execute("SELECT receipt_id FROM delivery_receipts WHERE attempt_id=? AND kind='response' AND native_message_id=?",
                (reservation.attempt_id, native)).fetchone()["receipt_id"]

    def finalize(self, token, receipt_id, *, ledger, journal=None):
        now = int(self.clock())
        with self.deliveries.transaction() as cursor:
            assert_epoch(cursor, token)
            receipt = cursor.execute("SELECT * FROM delivery_receipts WHERE receipt_id=? AND account_key=? FOR UPDATE",
                (receipt_id, token.account_key)).fetchone()
            attempt = cursor.execute("SELECT * FROM delivery_attempts WHERE attempt_id=?", (receipt["attempt_id"],)).fetchone()
            delivery = cursor.execute("SELECT * FROM deliveries WHERE delivery_id=? FOR UPDATE", (attempt["delivery_id"],)).fetchone()
            if receipt["applied_at"] is not None:
                return SendOutcome("committed", "", delivery["delivery_id"])
            endpoint = EndpointKey.parse(delivery["endpoint_key"])
            actor = ActorKey.parse(attempt["bot_actor_key"])
            body, metadata = self._projection(cursor, delivery)
            reply_target, quoted_index = self._reply_target(cursor, attempt, delivery, endpoint)
            native = receipt["native_message_id"]
            scope_key = cursor.execute("SELECT source_scope_key FROM delivery_plans WHERE plan_id=?",
                (delivery["plan_id"],)).fetchone()["source_scope_key"]
            stored = ledger.record_message(ConversationScope.from_key(scope_key), native_message_id=native,
                sender_native_user_id=actor.native_user_id, sender_display="Bot", body=body,
                occurred_at=receipt["observed_at"], direction="outbound",
                message_kind="command" if delivery["payload_mode"] == "ephemeral" or metadata else "chat",
                reply_to_native_message_id=reply_target, actor=actor, source_endpoint=endpoint,
                raw_event={"source": endpoint.account.platform, "delivery_id": delivery["delivery_id"],
                           "attempt_id": attempt["attempt_id"], "receipt_id": receipt_id,
                           "time_source": "receipt_observed", **metadata}, transaction_cursor=cursor)
            canonical = stored.canonical_message_id
            cursor.execute("""INSERT INTO qq_official_messages
                (message_id,account_key,endpoint_key,native_message_id,canonical_message_id,direction,ref_msg_idx,created_at)
                VALUES (?,?,?,?,?,'outbound',?,?) ON CONFLICT(endpoint_key,native_message_id) DO NOTHING""",
                (secrets.token_hex(16), token.account_key, endpoint.key, native, canonical, quoted_index, now))
            self._receipt_effects(cursor, token=token, endpoint=endpoint, attempt=attempt, receipt=receipt,
                                  canonical=canonical, now=now)
            if delivery["turn_id"] is not None:
                journal.link_send(delivery["turn_id"], canonical, node_id=f"outbox:{delivery['delivery_id']}",
                    chunk_index=delivery["part_index"], transaction_cursor=cursor, strict_association=True)
            cursor.execute("UPDATE delivery_attempts SET state='committed',acceptance='confirmed_yes',finished_at=? WHERE attempt_id=?",
                (now, attempt["attempt_id"]))
            cursor.execute("""UPDATE deliveries SET status='committed',native_message_id=?,lease_until=NULL,
                wait_reason=NULL,last_error='',updated_at=? WHERE delivery_id=?""", (native, now, delivery["delivery_id"]))
            cursor.execute("UPDATE delivery_receipts SET applied_at=? WHERE receipt_id=?", (now, receipt_id))
            return SendOutcome("committed", "", delivery["delivery_id"])

    def recover(self, token):
        with self.deliveries.transaction() as cursor:
            assert_epoch(cursor, token)
            cursor.execute("""UPDATE delivery_attempts SET state='ambiguous',acceptance='unknown',finished_at=?
                WHERE account_key=? AND state IN ('reserved','dispatched')""", (int(self.clock()), token.account_key))
            cursor.execute("""UPDATE deliveries SET status='ambiguous',wait_reason='restart_during_send',lease_until=NULL
                WHERE account_key=? AND status='sending'""", (token.account_key,))
            return tuple(r["receipt_id"] for r in cursor.execute(
                "SELECT receipt_id FROM delivery_receipts WHERE account_key=? AND applied_at IS NULL", (token.account_key,)).fetchall())
