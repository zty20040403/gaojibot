"""QQ VM action projections, native uploads and send-time admission."""
from __future__ import annotations
from ...application.vm_http import VMHTTP as SharedVMHTTP


import hashlib

import json

import mimetypes










from ...message_ir import MediaNode, MessageBody, TextNode, body_to_json

from ...platform_types import ActorKey, EndpointKey




from .file_upload import FileUploadError

from ...platform_delivery.identity_store import snapshot



from .plans import enqueue_plan

from .renderer import render_plan

from ...delivery_types import digest, stable_json

from ...application.vm_api import VMDenied



ACTION_TTL = 300

def vm_plan_idem(account_key: str, endpoint_key: str, request_id: str) -> str:
    return "qqp1:" + digest(stable_json(["qq-plan-v1", account_key, endpoint_key, "vm:" + request_id]))


def vm_delivery_denial(cursor, *, token, delivery, admission) -> str | None:
    plan = cursor.execute("SELECT * FROM delivery_plans WHERE plan_id=?", (delivery["plan_id"],)).fetchone()
    if plan is None or digest(plan["manifest_json"]) != plan["manifest_digest"]:
        return "vm_source_unavailable"
    manifest = json.loads(plan["manifest_json"])
    meta = manifest.get("vm_request")
    if not isinstance(meta, dict):
        return "vm_source_unavailable"
    endpoint = EndpointKey.parse(delivery["endpoint_key"])
    author = snapshot(cursor, endpoint.account)
    if author is None or delivery["requester_actor_key"] != author.bot_actor.key:
        return "vm_source_unavailable"
    session = cursor.execute(
        """SELECT 1 FROM qq_official_vm_sessions
        WHERE endpoint_key=? AND sandbox_id=? AND token_generation=? AND revoked_at IS NULL""",
        (endpoint.key, meta.get("sandbox_id"), meta.get("token_generation")),
    ).fetchone()
    if session is None:
        return "vm_token_revoked"
    if endpoint.kind == "private":
        peer = ActorKey(endpoint.account, "c2c_user", "", endpoint.native_conversation_id)
        if not callable(admission) or not admission(cursor, endpoint, peer):
            return "vm_endpoint_unavailable"
    return None



class VMHTTP(SharedVMHTTP):
    def __init__(self, lifecycle, runtime, app, logger):
        super().__init__(lifecycle, runtime, app, logger, plan_idem=vm_plan_idem, upload_error=FileUploadError)

    def _enqueue_say(self, current, *, generation: int, request_id: str, text: str):
        if type(text) is not str or not text.strip() or len(text) > 1800:
            raise ValueError("invalid_vm_text")
        rendered = render_plan(MessageBody((TextNode(0, text),)), current.endpoint)
        if rendered.status != "ready" or len(rendered.parts) != 1:
            raise ValueError("invalid_vm_text")
        meta = {
            "kind": "say",
            "request_id": request_id,
            "text": text,
            "sandbox_id": current.sandbox_id,
            "token_generation": current.token_generation,
        }
        with self.sessions.transaction() as cursor:
            self.sessions.check(cursor, current)
            now = int(self.sessions.clock())
            author = snapshot(cursor, current.endpoint.account)
            if author is None:
                raise VMDenied("vm_identity_unavailable", 503)
            ref = enqueue_plan(
                cursor,
                token=self.sessions.lease,
                rendered=rendered,
                requester=author.bot_actor,
                logical_key="vm:" + request_id,
                source_scope_key=current.scope_key,
                expires_at=now + ACTION_TTL,
                now=now,
                purpose="unsolicited",
                admission=self.runtime.store.admitted,
                source_generation=generation,
                vm_request=meta,
            )
            return ref.plan_id, ref.delivery_ids[0]


    def _enqueue_file(self, current, *, generation: int, request_id: str, path: str, filename: str, content: bytes, uploaded, image: bool = False):
        meta = {
            "kind": "send_image" if image else "send_file",
            "request_id": request_id,
            "path": path,
            "filename": filename,
            "sandbox_id": current.sandbox_id,
            "token_generation": current.token_generation,
        }
        label = ("图片：" if image else "文件：") + filename
        rendered = render_plan(MessageBody((TextNode(0, label),)), current.endpoint)
        mime = "audio/silk" if filename.lower().endswith(".silk") else (mimetypes.guess_type(filename)[0] or "application/octet-stream")
        kind = "image" if image or mime.startswith("image/") else ("audio" if mime == "audio/silk" else "file")
        sha = hashlib.sha256(content).hexdigest()
        with self.sessions.transaction() as cursor:
            self.sessions.check(cursor, current)
            now = int(self.sessions.clock())
            author = snapshot(cursor, current.endpoint.account)
            if author is None:
                raise VMDenied("vm_identity_unavailable", 503)
            ref = enqueue_plan(
                cursor,
                token=self.sessions.lease,
                rendered=rendered,
                requester=author.bot_actor,
                logical_key="vm:" + request_id,
                source_scope_key=current.scope_key,
                expires_at=min(now + ACTION_TTL, uploaded.expires_at),
                now=now,
                purpose="unsolicited",
                admission=self.runtime.store.admitted,
                source_generation=generation,
                vm_request=meta,
            )
            if ref.created:
                manifest = stable_json({
                    "v": 1,
                    "media": {"file_info": uploaded.file_info},
                    "vm_request": meta,
                    "source_native_message_id": "",
                })
                body = body_to_json(MessageBody((
                    MediaNode(0, kind, name=filename, mime=mime, source_type="qq_official_file",
                              raw_data={"sha256": sha, "size": len(content)}),
                )))
                cursor.execute(
                    "UPDATE delivery_plans SET manifest_json=?, manifest_digest=? WHERE plan_id=?",
                    (manifest, digest(manifest), ref.plan_id),
                )
                cursor.execute("UPDATE deliveries SET body_json=? WHERE plan_id=?", (body, ref.plan_id))
            return ref.plan_id, ref.delivery_ids[0]
