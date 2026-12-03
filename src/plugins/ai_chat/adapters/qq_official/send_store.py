"""Delivery records and receipt settlement used by the per-conversation sender."""
from __future__ import annotations

from contextlib import nullcontext
import json
import time

from src.plugins.ai_chat.message_ir import MediaNode, MessageBody, TextNode, body_to_json
from src.plugins.ai_chat.platform_types import ActorKey, EndpointKey

from .binding import control_authorized, control_for_delivery
from ...platform_delivery.identity_store import snapshot
from .job_actions import delivery_current
from ...platform_delivery.lease import assert_epoch
from ...platform_delivery.outbox import OutboxStore, native_id, stored_body
from ...execution_control import MigrationDenied
from .plans import DEFAULT_MAX_WAIT_SECONDS, enqueue_plan
from .renderer import content_payload, render_plan, restore_plan
from ...delivery_types import OutboxInvariantError, SendOutcome, SendReservation, digest, stable_json


def quote_needed(cursor, row):
    """Quote only on the first message of a reply when another inbound arrived later."""
    if not row["reply_to_native_message_id"] or row["source_canonical_message_id"] is None:
        return False
    if row["turn_id"] is not None and cursor.execute(
            "SELECT 1 FROM deliveries WHERE turn_id=? AND delivery_id<? LIMIT 1",
            (row["turn_id"], row["delivery_id"])).fetchone() is not None:
        return False
    return cursor.execute("""SELECT 1 FROM messages origin JOIN messages later
        ON later.conversation_id=origin.conversation_id AND later.canonical_message_id>origin.canonical_message_id
        WHERE origin.canonical_message_id=? AND later.direction='inbound' LIMIT 1""",
        (row["source_canonical_message_id"],)).fetchone() is not None


def _context_projection(cursor, delivery):
    if delivery["payload_mode"] == "ephemeral":
        if delivery["purpose"] != "binding_otp" or delivery["body_json"] != '{"v":1,"nodes":[]}':
            raise OutboxInvariantError("invalid_ephemeral_body")
        return MessageBody(), {}
    body = stored_body(delivery)
    plan = cursor.execute("SELECT manifest_json,manifest_digest FROM delivery_plans WHERE plan_id=?",
                          (delivery["plan_id"],)).fetchone()
    if plan is None:
        raise OutboxInvariantError("receipt_plan_missing")
    try:
        manifest = json.loads(plan["manifest_json"])
        control = manifest.get("control")
    except (TypeError, ValueError, AttributeError):
        raise OutboxInvariantError("receipt_plan_invalid") from None
    if not isinstance(control, dict) or control.get("kind") != "authenticated_control":
        return body, {}
    if (digest(plan["manifest_json"]) != plan["manifest_digest"]
            or set(control) != {"kind", "control_id"} or not isinstance(control["control_id"], str)):
        raise OutboxInvariantError("control_projection_integrity_conflict")
    decision = cursor.execute("""SELECT control_action FROM qq_official_inbound_events
        WHERE inbox_id=? AND account_key=? AND endpoint_key=? AND control_actor_key=?""",
        (control["control_id"], delivery["account_key"], delivery["endpoint_key"], delivery["requester_actor_key"])).fetchone()
    if decision is None or decision["control_action"] != "whoami":
        return body, {}
    return MessageBody((TextNode(0, "[身份查询已回复：具体平台身份标识已从会话上下文隐去，仅保留于受保护发送审计。]"),)), {
        "content_redacted": True, "redaction_reason": "qq_official_whoami_identity", "control_kind": "whoami",
    }


def _quote_target(cursor, attempt, delivery, endpoint):
    if attempt["payload_mode"] == "ephemeral":
        return None, None
    try:
        wire = json.loads(attempt["wire_payload_json"])
        reference = wire.get("message_reference")
        if reference is None:
            return None, None
        if not isinstance(reference, dict):
            raise ValueError
        index = native_id(reference.get("message_id"))
    except (TypeError, ValueError, AttributeError, OutboxInvariantError):
        raise OutboxInvariantError("invalid_attempt_reference") from None
    rows = cursor.execute("""SELECT native_message_id,ambiguous FROM qq_official_message_indexes
        WHERE account_key=? AND endpoint_key=? AND index_value=? AND index_kind IN ('msg_idx','ref_idx')""",
        (endpoint.account.key, endpoint.key, index)).fetchall()
    if (not rows or any(row["ambiguous"] for row in rows)
            or {row["native_message_id"] for row in rows} != {delivery["reply_to_native_message_id"]}):
        return None, index
    return delivery["reply_to_native_message_id"], index


def _record_reference(cursor, endpoint, native, canonical, ref_idx, now):
    if ref_idx is None:
        return False
    old = cursor.execute("""SELECT native_message_id,canonical_message_id,ambiguous FROM qq_official_message_indexes
        WHERE account_key=? AND endpoint_key=? AND index_value=?""",
        (endpoint.account.key, endpoint.key, ref_idx)).fetchall()
    conflict = any(row["ambiguous"] or row["native_message_id"] != native
                   or row["canonical_message_id"] != canonical for row in old)
    if conflict:
        cursor.execute("""UPDATE qq_official_message_indexes SET ambiguous=TRUE,updated_at=?
            WHERE account_key=? AND endpoint_key=? AND index_value=?""",
            (now, endpoint.account.key, endpoint.key, ref_idx))
    cursor.execute("""INSERT INTO qq_official_message_indexes
        (endpoint_key,account_key,index_kind,index_value,native_message_id,canonical_message_id,ambiguous,created_at,updated_at)
        VALUES (?,?,'ref_idx',?,?,?,?,?,?) ON CONFLICT(endpoint_key,index_kind,index_value) DO UPDATE SET
            ambiguous=qq_official_message_indexes.ambiguous OR EXCLUDED.ambiguous
                OR qq_official_message_indexes.native_message_id<>EXCLUDED.native_message_id
                OR qq_official_message_indexes.canonical_message_id IS DISTINCT FROM EXCLUDED.canonical_message_id,
            updated_at=EXCLUDED.updated_at""",
        (endpoint.key, endpoint.account.key, ref_idx, native, canonical, conflict, now, now))
    return conflict


class OfficialSendStore(OutboxStore):
    def __init__(self, deliveries, *, admission, clock=time.time,
                 mention_authority=None, max_wait_seconds=DEFAULT_MAX_WAIT_SECONDS,
                 source_guard=None):
        super().__init__(deliveries, clock=clock)
        self.admission = admission
        self.mention_authority = mention_authority or (lambda cursor, endpoint: frozenset())
        self.max_wait_seconds = max_wait_seconds
        self.source_guard = source_guard

    def enqueue(self, token, *, rendered, requester, logical_key, source_scope_key,
                expires_at, purpose="final", source_native_message_id="",
                source_canonical_message_id=None, turn_id=None,
                transaction_cursor=None, control_reply_id=None, source_proof=None):
        now = int(self.clock())
        with (nullcontext(transaction_cursor) if transaction_cursor is not None else self.deliveries.transaction()) as cursor:
            ref = enqueue_plan(cursor, token=token, rendered=rendered, requester=requester,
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
            ref = enqueue_plan(cursor, token=token,
                rendered=render_plan(MessageBody((TextNode(0, "文件：" + filename),)), endpoint),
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
                if digest(plan['manifest_json']) != plan['manifest_digest'] or json.loads(plan['manifest_json']).get('job_request') != job_request:
                    raise OutboxInvariantError('job_request_conflict')
            if ref.created:
                manifest_data = {"v": 1, "media": {"file_info": uploaded.file_info},
                    "source_native_message_id": source_native_message_id or ""}
                if job_request is not None:
                    manifest_data['job_request'] = job_request
                manifest = stable_json(manifest_data)
                kind = "audio" if mime == "audio/silk" else "image" if mime.startswith("image/") else "file"
                body = body_to_json(MessageBody((MediaNode(0, kind, name=filename, mime=mime,
                    source_type="qq_official_file", raw_data={"sha256": sha256, "size": byte_size}),)))
                cursor.execute("UPDATE delivery_plans SET manifest_json=?,manifest_digest=? WHERE plan_id=?",
                               (manifest, digest(manifest), ref.plan_id))
                cursor.execute("UPDATE deliveries SET body_json=? WHERE plan_id=?", (body, ref.plan_id))
            return ref

    def _content(self, cursor, row, endpoint):
        plan = cursor.execute("SELECT * FROM delivery_plans WHERE plan_id=?", (row["plan_id"],)).fetchone()
        if plan is None or digest(plan["manifest_json"]) != plan["manifest_digest"]:
            raise OutboxInvariantError("delivery_manifest_corrupt")
        manifest = json.loads(plan["manifest_json"])
        if manifest.get("v") != 1 or manifest.get("source_native_message_id") != row["reply_to_native_message_id"]:
            raise OutboxInvariantError("delivery_manifest_conflict")
        control = manifest.get('control')
        if isinstance(control, dict) and control.get('kind') == 'binding_preview':
            return None
        if "media" in manifest:
            return {"msg_type": 7, "media": manifest["media"]}
        rendered = restore_plan(manifest["rendered"], endpoint=endpoint,
            allowed_mentions=self.mention_authority(cursor, endpoint) | frozenset({ActorKey.parse(row["requester_actor_key"])}),
            max_chars=20000, max_parts=16)
        return content_payload(rendered, row["part_index"], plain_fallback=row["variant"] == "plain_fallback")

    def latest_inbound(self, endpoint):
        with self.deliveries.transaction() as cursor:
            return cursor.execute("""SELECT native_message_id,received_at FROM qq_official_inbound_events
                WHERE endpoint_key=? AND native_message_id IS NOT NULL
                AND event_type IN ('GROUP_AT_MESSAGE_CREATE','GROUP_MESSAGE_CREATE','C2C_MESSAGE_CREATE')
                AND echo_state='not_echo' AND status NOT IN ('quarantined','revoked')
                ORDER BY accepted_order DESC LIMIT 1""", (endpoint.key,)).fetchone()

    def passive_history(self, endpoint, msg_id):
        with self.deliveries.transaction() as cursor:
            return cursor.execute("""SELECT COALESCE(MAX(a.msg_seq),0) AS seq,
                COUNT(*) FILTER (WHERE a.acceptance<>'confirmed_no') AS used
                FROM delivery_attempts a JOIN deliveries d USING(delivery_id)
                WHERE a.endpoint_key=? AND a.send_mode='passive'
                AND COALESCE(a.wire_payload_json::jsonb->>'msg_id',
                    a.wire_payload_json::jsonb#>>'{routing,msg_id}',d.reply_to_native_message_id)=?""",
                (endpoint.key, msg_id)).fetchone()

    def route(self, endpoint):
        with self.deliveries.transaction() as cursor:
            return cursor.execute("SELECT * FROM qq_official_endpoints WHERE endpoint_key=?", (endpoint.key,)).fetchone()

    def allow_proactive(self, token, endpoint):
        with self.deliveries.transaction() as cursor:
            assert_epoch(cursor, token)
            cursor.execute("""UPDATE qq_official_endpoints SET proactive_state='allowed',updated_at=?
                WHERE endpoint_key=? AND account_key=? AND proactive_state='unknown'""",
                (int(self.clock()), endpoint.key, token.account_key))

    def deny_proactive(self, token, endpoint):
        with self.deliveries.transaction() as cursor:
            assert_epoch(cursor, token)
            cursor.execute("UPDATE qq_official_endpoints SET proactive_state='denied',updated_at=? WHERE endpoint_key=?",
                (int(self.clock()), endpoint.key))

    def _conversation_permitted(self, cursor, row, token):
        from .conversation_control import permitted
        if row['purpose'] == 'unsolicited' and row['source_canonical_message_id'] is not None:
            if self.source_guard is None:
                return False
            plan = cursor.execute('SELECT * FROM delivery_plans WHERE plan_id=?', (row['plan_id'],)).fetchone()
            try:
                if not self.source_guard(cursor, token=token, plan=plan, operation='prepare', now=int(self.clock())):
                    return False
            except MigrationDenied:
                return False
        if control_for_delivery(cursor, row):
            return True
        plan = cursor.execute("SELECT conversation_generation,manifest_json,manifest_digest FROM delivery_plans WHERE plan_id=?", (row["plan_id"],)).fetchone()
        if plan is not None and row['purpose'] == 'requested_artifact':
            if digest(plan['manifest_json']) != plan['manifest_digest']:
                return False
            meta = json.loads(plan['manifest_json']).get('job_request')
            if meta is not None and not delivery_current(cursor, row, meta):
                return False
        command = cursor.execute("SELECT 1 FROM qq_official_turn_executions WHERE plan_id=? AND execution_kind='command'",
            (row["plan_id"],)).fetchone() is not None
        return plan is not None and permitted(cursor, EndpointKey.parse(row["endpoint_key"]),
            canonical=row["source_canonical_message_id"], generation=plan["conversation_generation"], commands=command)

    def _vm_authorized(self, cursor, token, row):
        if ActorKey.parse(row["requester_actor_key"]).identity_kind == "bot":
            from .vm_http import vm_delivery_denial
            reason = vm_delivery_denial(cursor, token=token, delivery=row, admission=self.admission)
            return reason is None, reason
        return None, None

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
            return self._vm_authorized(cursor, token, row)[1]

    def prepare(self, token, delivery_id, *, send_mode, msg_id=None, msg_seq=None):
        now = int(self.clock())
        with self.deliveries.transaction() as cursor:
            assert_epoch(cursor, token)
            row = cursor.execute("SELECT * FROM deliveries WHERE delivery_id=? AND account_key=? FOR UPDATE",
                (delivery_id, token.account_key)).fetchone()
            if row is None:
                return SendOutcome("failed", "delivery_not_found", delivery_id)
            if row["status"] != "pending":
                return SendOutcome(row["status"], row["wait_reason"] or "", delivery_id)
            if row['payload_mode'] == 'ephemeral':
                return self._finish(cursor, token, row, 'cancelled', 'retired_ephemeral_delivery', now)
            endpoint = EndpointKey.parse(row["endpoint_key"])
            actor = ActorKey.parse(row["requester_actor_key"])
            route = cursor.execute("SELECT * FROM qq_official_endpoints WHERE endpoint_key=?", (endpoint.key,)).fetchone()
            if not self._conversation_permitted(cursor, row, token):
                return self._finish(cursor, token, row, "cancelled", "conversation_stopped_or_replaced", now)
            control = control_for_delivery(cursor, row)
            vm_ok, vm_error = self._vm_authorized(cursor, token, row)
            authorized = vm_ok if vm_ok is not None else (
                control_authorized(cursor, control, endpoint, actor) if control else self.admission(cursor, endpoint, actor))
            if not authorized or route["membership_state"] != "present" or route["binding_state"] == "revoked":
                return self._finish(cursor, token, row, "failed", vm_error or "delivery_not_authorized", now)
            if now >= row["expires_at"]:
                return self._finish(cursor, token, row, "failed", "delivery_expired", now)
            payload = self._content(cursor, row, endpoint)
            if payload is None:
                return self._finish(cursor, token, row, 'cancelled', 'retired_binding_preview', now)
            if send_mode == "passive":
                payload.update(msg_id=msg_id, msg_seq=msg_seq)
            indexes = cursor.execute("""SELECT index_value,ambiguous FROM qq_official_message_indexes
                WHERE endpoint_key=? AND native_message_id=? AND index_kind IN ('msg_idx','ref_idx')""",
                (endpoint.key, row["reply_to_native_message_id"])).fetchall() if quote_needed(cursor, row) else []
            if indexes and not any(r["ambiguous"] for r in indexes) and len({r["index_value"] for r in indexes}) == 1:
                payload["message_reference"] = {"message_id": indexes[0]["index_value"]}
            wire = stable_json(payload)
            wire_digest = digest(wire)
            author = snapshot(cursor, endpoint.account)
            fields = dict(account_key=token.account_key, endpoint_key=endpoint.key, fencing_epoch=token.epoch,
                endpoint_generation=row["endpoint_generation"], route_epoch=row["route_epoch"],
                capability_revision=route["capability_revision"], bot_actor_key=author.bot_actor.key,
                bot_identity_source=author.source, bot_identity_revision=author.revision, send_mode=send_mode,
                window_id=None, msg_seq=msg_seq, window_charge_state="none", payload_mode=row["payload_mode"],
                payload_digest=wire_digest, digest_scheme=row["digest_scheme"], digest_key_id=row["digest_key_id"],
                wire_payload_json=wire, wire_storage_digest=None, send_by_at=now + 30)
            claimed = self.begin_attempt(cursor, delivery_id, token=token, expected_attempts=row["attempts"],
                                         fields=fields, now=now)
            if claimed is None:
                return SendOutcome("sending", "", delivery_id)
            return SendReservation(delivery_id, claimed["current_attempt_id"], claimed["attempts"], token.epoch,
                endpoint, wire, wire_digest, now + 30, row["payload_mode"])

    def capture_receipt(self, reservation, body):
        return self.record_receipt(reservation, body["id"], (body.get("ext_info") or {}).get("ref_idx"))

    def _projection(self, cursor, delivery):
        return _context_projection(cursor, delivery)

    def _reply_target(self, cursor, attempt, delivery, endpoint):
        return _quote_target(cursor, attempt, delivery, endpoint)

    def _receipt_effects(self, cursor, *, token, endpoint, attempt, receipt, canonical, now):
        _record_reference(cursor, endpoint, receipt["native_message_id"], canonical, receipt["ref_idx"], now)
        if attempt["send_mode"] == "proactive" and endpoint.kind == "group":
            cursor.execute("""UPDATE qq_official_endpoints SET proactive_state='allowed',updated_at=?
                WHERE endpoint_key=? AND account_key=? AND proactive_state='unknown'""",
                (now, endpoint.key, token.account_key))
