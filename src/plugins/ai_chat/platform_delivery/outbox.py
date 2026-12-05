"""Shared outbox transactions on deliveries, delivery_attempts and delivery_receipts.

The adapter subclass supplies wire preparation, native receipt parsing and the
platform effects of an accepted send; this module owns ordering, attempt rows,
receipt settlement and restart recovery.
"""
from __future__ import annotations

from contextlib import nullcontext
import json
import secrets
import time

from src.plugins.ai_chat.conversation_scope import ConversationScope
from src.plugins.ai_chat.message_ir import MessageBody, body_from_json, body_to_json
from src.plugins.ai_chat.platform_types import ActorKey, EndpointKey

from ..delivery_types import OutboxInvariantError, PlanRef, SendOutcome, SendReservation, digest, stable_json
from .identity_store import snapshot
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


PURPOSE_PRIORITIES = {
    "final": 0,
    "requested_artifact": 0,
    "background_result": 10,
    "progress": 20,
    "unsolicited": 30,
}
DEFAULT_MAX_WAIT_SECONDS = 86400
MAX_WAIT_SECONDS = 7 * 86400


def validate_wait_limit(value: int) -> None:
    if type(value) is not int or not 1 <= value <= MAX_WAIT_SECONDS:
        raise OutboxInvariantError("invalid_wait_limit")


def enqueue_plan(cursor, *, token, requester, logical_key, source_scope_key, expires_at, now,
                 parts, authorize, freeze, conversation, purpose="final", source_native_message_id="",
                 source_canonical_message_id=None, turn_id=None, admission=None, epoch_guard=assert_epoch,
                 max_wait_seconds=DEFAULT_MAX_WAIT_SECONDS, source_guard=None, source_proof=None) -> PlanRef:
    """Freeze and enqueue ordered parts; adapter callbacks use this transaction."""
    epoch_guard(cursor, token)

    def require_source(plan_id):
        if source_guard is None:
            return
        plan = cursor.execute("SELECT * FROM delivery_plans WHERE plan_id=?", (plan_id,)).fetchone()
        if source_guard(cursor, token=token, plan=plan, operation="enqueue",
                        logical_key=logical_key, source_proof=source_proof, now=now) is not True:
            raise OutboxInvariantError("delivery_source_unavailable")

    validate_wait_limit(max_wait_seconds)
    endpoint, bodies = parts()
    if (not isinstance(requester, ActorKey) or not requester.matches_endpoint(endpoint)
            or token.account_key != endpoint.account.key
            or purpose not in PURPOSE_PRIORITIES or not callable(admission)
            or not isinstance(logical_key, str) or not logical_key or len(logical_key.encode()) > 4096
            or not isinstance(source_scope_key, str) or not 1 <= len(source_scope_key.encode()) <= 1000
            or type(now) is not int or type(expires_at) is not int
            or not 0 <= now < expires_at <= 2**63 - 1):
        raise OutboxInvariantError("invalid_delivery_plan")
    if expires_at - now > max_wait_seconds:
        raise OutboxInvariantError("delivery_wait_limit_exceeded")
    if (len(endpoint.account.key.encode()) > 512 or len(endpoint.key.encode()) > 1000
            or len(requester.key.encode()) > 1280
            or not isinstance(source_native_message_id, str)
            or len(source_native_message_id.encode()) > 256):
        raise OutboxInvariantError("invalid_delivery_namespace")
    endpoint_row = cursor.execute("""SELECT * FROM qq_official_endpoints
        WHERE account_key=? AND endpoint_key=? FOR UPDATE""", (token.account_key, endpoint.key)).fetchone()
    if endpoint_row is None or EndpointKey.parse(endpoint_row["endpoint_key"]) != endpoint:
        raise OutboxInvariantError("delivery_endpoint_unavailable")
    authorization = authorize(cursor, endpoint, endpoint_row)
    manifest, idem, part_keys, contents = freeze(authorization)
    generation = conversation(cursor, endpoint, authorization)
    immutable = dict(conversation_generation=generation,
        account_key=token.account_key, endpoint_key=endpoint.key,
        requester_actor_key=requester.key, source_scope_key=source_scope_key,
        source_canonical_message_id=source_canonical_message_id, turn_id=turn_id,
        endpoint_generation=endpoint_row["generation"], route_epoch=endpoint_row["route_epoch"],
        capability_revision=endpoint_row["capability_revision"], purpose=purpose, payload_mode="persistent",
        manifest_json=manifest, manifest_digest=digest(manifest), digest_scheme="sha256", digest_key_id=None,
        part_count=len(bodies), expires_at=expires_at, priority=PURPOSE_PRIORITIES[purpose])
    existing = cursor.execute("SELECT * FROM delivery_plans WHERE idempotency_key=?", (idem,)).fetchone()
    if existing is not None:
        rows = cursor.execute("SELECT delivery_id FROM deliveries WHERE plan_id=? ORDER BY part_index", (existing["plan_id"],)).fetchall()
        require_source(existing["plan_id"])
        return PlanRef(existing["plan_id"], tuple(r["delivery_id"] for r in rows), False)
    plan_id = secrets.token_hex(16)
    fields = {"plan_id": plan_id, "idempotency_key": idem, **immutable, "created_at": now}
    cursor.execute("INSERT INTO delivery_plans (" + ",".join(fields) + ") VALUES (" + ",".join("?" for _ in fields) + ")", tuple(fields.values()))
    delivery_ids = []
    for i, body in enumerate(bodies):
        part_idem = part_keys[i]
        payload_digest = digest(stable_json(contents[i]))
        fields = dict(idempotency_key=part_idem, source_scope_key=source_scope_key,
            source_canonical_message_id=source_canonical_message_id, turn_id=turn_id,
            target_platform=endpoint.account.platform, target_kind=endpoint.kind,
            target_native_conversation_id=endpoint.native_conversation_id,
            reply_to_native_message_id=source_native_message_id, body_json=body_to_json(body),
            content_fingerprint=payload_digest, status="pending", attempts=0,
            next_attempt_at=now, native_message_id="", last_error="", created_at=now, updated_at=now,
            plan_id=plan_id, part_index=i, account_key=token.account_key, endpoint_key=endpoint.key,
            requester_actor_key=requester.key, endpoint_generation=endpoint_row["generation"],
            route_epoch=endpoint_row["route_epoch"], capability_revision=endpoint_row["capability_revision"],
            purpose=purpose, payload_mode="persistent", variant="primary", payload_digest=payload_digest,
            digest_scheme="sha256", digest_key_id=None, priority=PURPOSE_PRIORITIES[purpose], expires_at=expires_at)
        row = cursor.execute("INSERT INTO deliveries (" + ",".join(fields) + ") VALUES (" + ",".join("?" for _ in fields) + ") RETURNING delivery_id", tuple(fields.values())).fetchone()
        delivery_ids.append(row["delivery_id"])
    require_source(plan_id)
    return PlanRef(plan_id, tuple(delivery_ids), True)


class OutboxStore:
    def __init__(self, deliveries, *, admission, clock=time.time,
                 max_wait_seconds=DEFAULT_MAX_WAIT_SECONDS, source_guard=None):
        self.deliveries, self.clock = deliveries, clock
        self.admission, self.max_wait_seconds, self.source_guard = admission, max_wait_seconds, source_guard

    def _enqueue_plan(self, cursor, **request):
        raise NotImplementedError

    def _render_media(self, endpoint, filename):
        raise NotImplementedError

    def _media_content(self, **media):
        """Frozen platform manifest and canonical media body."""
        raise NotImplementedError

    def _media_request_matches(self, manifest, job_request):
        raise NotImplementedError

    def _freeze_media_manifest(self, cursor, plan_id, manifest):
        return manifest

    def enqueue(self, token, *, rendered, requester, logical_key, source_scope_key,
                expires_at, purpose="final", source_native_message_id="",
                source_canonical_message_id=None, turn_id=None,
                transaction_cursor=None, control_reply_id=None, source_proof=None):
        now = int(self.clock())
        with (nullcontext(transaction_cursor) if transaction_cursor is not None else self.deliveries.transaction()) as cursor:
            ref = self._enqueue_plan(cursor, token=token, rendered=rendered, requester=requester,
                logical_key=logical_key, source_scope_key=source_scope_key, expires_at=expires_at, now=now,
                purpose=purpose, source_native_message_id=source_native_message_id,
                source_canonical_message_id=source_canonical_message_id, turn_id=turn_id,
                admission=self.admission, control_reply_id=control_reply_id,
                max_wait_seconds=self.max_wait_seconds,
                source_guard=None if purpose == "progress" else self.source_guard,
                source_proof=source_proof)
        return ref

    def enqueue_media(self, token, *, endpoint, requester, filename, sha256, byte_size, mime,
                      uploaded, logical_key, source_scope_key, expires_at, source_native_message_id="",
                      source_canonical_message_id=None, turn_id=None, source_generation=None,
                      purpose='requested_artifact', source_proof=None, job_request=None, transaction_cursor=None):
        now = int(self.clock())
        with (nullcontext(transaction_cursor) if transaction_cursor is not None else self.deliveries.transaction()) as cursor:
            ref = self._enqueue_plan(cursor, token=token,
                rendered=self._render_media(endpoint, filename),
                requester=requester, logical_key=logical_key, source_scope_key=source_scope_key,
                source_native_message_id=source_native_message_id or "",
                source_canonical_message_id=source_canonical_message_id, turn_id=turn_id,
                expires_at=expires_at, now=now, purpose=purpose,
                admission=self.admission, max_wait_seconds=self.max_wait_seconds,
                source_generation=source_generation,
                source_guard=self.source_guard if purpose == 'unsolicited' else None,
                source_proof=source_proof)
            if not ref.created and job_request is not None:
                plan = cursor.execute('SELECT manifest_json,manifest_digest FROM delivery_plans WHERE plan_id=?',
                                      (ref.plan_id,)).fetchone()
                if digest(plan['manifest_json']) != plan['manifest_digest'] or not self._media_request_matches(plan['manifest_json'], job_request):
                    raise OutboxInvariantError('job_request_conflict')
            if ref.created:
                manifest, body = self._media_content(uploaded=uploaded, filename=filename, sha256=sha256,
                    byte_size=byte_size, mime=mime, source_native_message_id=source_native_message_id,
                    job_request=job_request)
                manifest = self._freeze_media_manifest(cursor, ref.plan_id, manifest)
                cursor.execute("UPDATE delivery_plans SET manifest_json=?,manifest_digest=? WHERE plan_id=?",
                               (manifest, digest(manifest), ref.plan_id))
                cursor.execute("UPDATE deliveries SET body_json=? WHERE plan_id=?", (body, ref.plan_id))
            return ref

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

    def attempt_current(self, token, reservation):
        return self.attempt_denial(token, reservation) is None

    def attempt_denial(self, token, reservation):
        with self.deliveries.transaction() as cursor:
            assert_epoch(cursor, token)
            row = cursor.execute("SELECT * FROM deliveries WHERE delivery_id=? AND account_key=?",
                (reservation.delivery_id, token.account_key)).fetchone()
            if row is None or row["current_attempt_id"] != reservation.attempt_id or row["status"] != "sending":
                return "delivery_attempt_replaced"
            if not self._conversation_permitted(cursor, row, token):
                return "conversation_stopped_or_replaced"
            return self._delivery_denial(cursor, token, row)

    def _conversation_permitted(self, cursor, row, token):
        raise NotImplementedError

    def _delivery_denial(self, cursor, token, row):
        raise NotImplementedError

    def _prepare_target(self, cursor, token, row, now):
        raise NotImplementedError

    def _prepare_authorized(self, cursor, token, row, endpoint, actor, route):
        raise NotImplementedError

    def _prepare_payload(self, cursor, token, row, endpoint, now, **platform):
        raise NotImplementedError

    def _attempt_fields(self, **platform):
        raise NotImplementedError

    def prepare(self, token, delivery_id, **platform):
        now = int(self.clock())
        with self.deliveries.transaction() as cursor:
            assert_epoch(cursor, token)
            row = cursor.execute("SELECT * FROM deliveries WHERE delivery_id=? AND account_key=? FOR UPDATE",
                (delivery_id, token.account_key)).fetchone()
            if row is None:
                return SendOutcome("failed", "delivery_not_found", delivery_id)
            if row["status"] != "pending":
                return SendOutcome(row["status"], row["wait_reason"] or "", delivery_id)
            target = self._prepare_target(cursor, token, row, now)
            if isinstance(target, SendOutcome):
                return target
            endpoint, actor, route = target
            if not self._conversation_permitted(cursor, row, token):
                return self._finish(cursor, token, row, "cancelled", "conversation_stopped_or_replaced", now)
            authorized, reason = self._prepare_authorized(cursor, token, row, endpoint, actor, route)
            if not authorized:
                return self._finish(cursor, token, row, "failed", reason, now)
            if now >= row["expires_at"]:
                return self._finish(cursor, token, row, "failed", "delivery_expired", now)
            wire = self._prepare_payload(cursor, token, row, endpoint, now, **platform)
            if isinstance(wire, SendOutcome):
                return wire
            wire_digest = digest(wire)
            author = snapshot(cursor, endpoint.account)
            fields = dict(account_key=token.account_key, endpoint_key=endpoint.key, fencing_epoch=token.epoch,
                endpoint_generation=row["endpoint_generation"], route_epoch=row["route_epoch"],
                capability_revision=route["capability_revision"], bot_actor_key=author.bot_actor.key,
                bot_identity_source=author.source, bot_identity_revision=author.revision, **self._attempt_fields(**platform),
                payload_mode=row["payload_mode"],
                payload_digest=wire_digest, digest_scheme=row["digest_scheme"], digest_key_id=row["digest_key_id"],
                wire_payload_json=wire, wire_storage_digest=None, send_by_at=now + 30)
            claimed = self.begin_attempt(cursor, delivery_id, token=token, expected_attempts=row["attempts"],
                                         fields=fields, now=now)
            if claimed is None:
                return SendOutcome("sending", "", delivery_id)
            return SendReservation(delivery_id, claimed["current_attempt_id"], claimed["attempts"], token.epoch,
                endpoint, wire, wire_digest, now + 30, row["payload_mode"])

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
