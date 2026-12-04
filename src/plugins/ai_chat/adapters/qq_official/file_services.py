"""QQ upload configuration and native media enqueue/send policy."""
from __future__ import annotations
from ...application.file_services import FileServices as SharedFileServices

from dataclasses import dataclass, field

import hashlib

import mimetypes

from pathlib import Path

from src.plugins.ai_chat.application.owned_sandbox import (
    GenerationLimits,
    safe_filename,
)


from src.plugins.ai_chat.platform_types import ActorKey, EndpointKey

from ...platform_delivery.conversation_control import permitted

from .file_upload import FileUploadError, FileUploader, MAX_FILE_BYTES



from ...delivery_types import SendOutcome


@dataclass(frozen=True)
class FileServiceConfig:
    private_directory: Path | None = field(default=None, repr=False)
    manager: object = field(default=None, repr=False)
    generation_enabled: bool = False
    generation_limits: GenerationLimits = GenerationLimits(
        max_file_bytes=MAX_FILE_BYTES, max_total_artifact_bytes=512 * 1024 * 1024
    )
    max_file_bytes: int = MAX_FILE_BYTES
    quota_bytes: int = 2 * 1024 * 1024 * 1024
    max_artifacts: int = 1000
    min_free_bytes: int = 0
    account_capacity: int = 16
    actor_capacity: int = 4
    destroy_expired_resources: bool = True
    existing_artifact_authority: object = None


def file_services_factory(config=None):
    async def create(runtime, token, rest):
        return FileServices(runtime, token, rest, config) if config is not None else None
    return create



class FileServices(SharedFileServices):
    def __init__(self, runtime, token, rest, config):
        super().__init__(runtime, token, config,
            uploader=FileUploader(rest, clock=runtime.store.clock),
            max_file_bytes=MAX_FILE_BYTES, artifact_prefix='qqfile:')

    async def send_bytes(self, *, endpoint: EndpointKey, requester: ActorKey, content: bytes,
                         filename: str, logical_key: str, source_scope_key: str, expires_at: int,
                         source_native_message_id: str = "", source_canonical_message_id: int | None = None,
                         turn_id: int | None = None, source_generation: int | None = None,
                         current=None, defer: bool = False, purpose: str = 'requested_artifact', source_proof=None,
                         job_request=None, check_transaction=None):
        """Upload and send; with defer=True, upload and return a function that queues it."""
        filename = safe_filename(filename)
        size = len(content)
        cap = min(MAX_FILE_BYTES, self.config.max_file_bytes)
        if size <= 0:
            raise FileUploadError("文件为空，无法发送。")
        if size > cap:
            raise FileUploadError("文件超过上限，无法上传。")
        if self.runtime.sender is None:
            raise FileUploadError("官方发送通道当前未就绪，请稍后重试。")

        def check_route():
            with self.transaction() as cursor:
                self._account(cursor)
                if not self._route(cursor, endpoint, requester, size):
                    raise FileUploadError("当前会话没有文件发送权限。")
                if not permitted(cursor, endpoint, canonical=source_canonical_message_id, generation=source_generation):
                    raise FileUploadError("当前会话已停止或已重置。")

        await self.calls(check_route)
        uploaded = await self.uploader.upload(endpoint, content, filename, current=current or self._fence)
        mime = "audio/silk" if filename.lower().endswith(".silk") else (
            mimetypes.guess_type(filename)[0] or "application/octet-stream"
        )
        sha256 = hashlib.sha256(content).hexdigest()

        def enqueue(cursor):
            self._account(cursor)
            if check_transaction is not None:
                check_transaction(cursor)
            ref = self.runtime.outbox.enqueue_media(
                self.token,
                endpoint=endpoint,
                requester=requester,
                filename=filename,
                sha256=sha256,
                byte_size=size,
                mime=mime,
                uploaded=uploaded,
                logical_key=logical_key,
                source_scope_key=source_scope_key,
                expires_at=min(expires_at, uploaded.expires_at),
                source_native_message_id=source_native_message_id,
                source_canonical_message_id=source_canonical_message_id,
                turn_id=turn_id,
                source_generation=source_generation,
                purpose=purpose,
                source_proof=source_proof,
                job_request=job_request,
                transaction_cursor=cursor,
            )
            return ref

        if defer:
            # The caller queues it in its own transaction, e.g. right after the reply text.
            return lambda cursor: enqueue(cursor).delivery_ids[0]

        def enqueue_now():
            with self.transaction() as cursor:
                return enqueue(cursor)

        ref = await self.calls(enqueue_now)
        delivery_id = ref.delivery_ids[0]
        if not ref.created and job_request is not None:
            row = await self.calls(self.runtime.outbox.get, self.token, delivery_id)
            return SendOutcome(row['status'], row['wait_reason'] or '', delivery_id)
        outcome = await self.runtime.sender.send_delivery(delivery_id)
        if outcome.status == "failed":
            reason = "这个群没开主动发言，请群主打开" if outcome.reason == "proactive_disabled_no_reply_window" else outcome.reason
            raise FileUploadError(f"文件消息发送失败：{reason}")
        if outcome.status == "ambiguous":
            raise FileUploadError("文件已上传，但消息可能没发出去；请先查看群里的文件，避免重复发送。")
        return outcome
