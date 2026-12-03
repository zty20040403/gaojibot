"""QQ turn rendering, long-reply files, native readiness and recall."""
from __future__ import annotations

from dataclasses import dataclass
import time

from ...platform_delivery.executions import ExecutionBinding
from ...platform_delivery.turn_platform import PlatformBoundaryError, TurnPlatform
from ...message_ir import MessageBody
from ...platform_types import EffectiveCapabilities, InboundMessage, PlatformFeatures
from .mentions import parse_mention_body
from .progress import ProgressEmitter
from .renderer import render_plan


@dataclass(frozen=True)
class TurnDeliveryPolicy:
    markdown: bool = True
    max_chars: int = 2000
    max_parts: int = 4
    max_bytes: int | None = None
    max_wait_seconds: int = 86400
    file_link_ttl_seconds: int = 3600

    def __post_init__(self):
        if type(self.markdown) is not bool:
            raise PlatformBoundaryError("invalid_delivery_policy")
        if (type(self.max_chars) is not int or not 1 <= self.max_chars <= 20000
                or type(self.max_parts) is not int or not 1 <= self.max_parts <= 16
                or (self.max_bytes is not None and (type(self.max_bytes) is not int
                    or not 1 <= self.max_bytes <= 1024 * 1024))
                or type(self.max_wait_seconds) is not int or not 1 <= self.max_wait_seconds <= 7 * 86400
                or type(self.file_link_ttl_seconds) is not int or not 60 <= self.file_link_ttl_seconds <= 3600):
            raise PlatformBoundaryError("invalid_delivery_policy")

    def turn_policy(self) -> TurnDeliveryPolicy:
        return self


OVERFLOW_HEAD_CHARS = 1500
OVERFLOW_FILENAME = "完整回答.md"


async def _summary(text: str, summarize) -> str:
    if summarize is not None:
        try:
            summary = (await summarize(text)).strip()
        except Exception:
            # Any model failure falls back to the opening; the reply must still go out.
            summary = ""
        if summary:
            return summary[:OVERFLOW_HEAD_CHARS]
    head = text[:OVERFLOW_HEAD_CHARS]
    cut = head.rfind("\n\n")
    return head[:cut] if cut > 0 else head


class OfficialTurnPlatform(TurnPlatform):
    features = PlatformFeatures(markdown=True)
    platform_name = "qq-official"
    delivery_policy = TurnDeliveryPolicy
    progress_emitter = ProgressEmitter

    def __init__(self, inbound: InboundMessage, *, execution: ExecutionBinding,
                 outbox, database_calls, transport_state, sender_wake=None,
                 policy=None, clock=time.time, rest_provider=None, file_provider=None):
        super().__init__(inbound, execution=execution, outbox=outbox, database_calls=database_calls,
                         transport_state=transport_state, sender_wake=sender_wake, policy=policy,
                         clock=clock)
        self._rest_provider, self._file_provider = rest_provider, file_provider

    def logical_key(self):
        return "qq-turn-result:" + self.execution.handle.execution_id

    def _native_readiness(self, cursor, route):
        if route["binding_state"] == "revoked" or (self.endpoint.kind == "group" and route["binding_state"] != "active"):
            return "binding_unavailable"
        return None

    def _delivery_condition(self, route):
        return "passive_candidate" if route["proactive_state"] == "denied" else "proactive_candidate"

    async def effective_capabilities(self, endpoint):
        self._endpoint(endpoint)
        return EffectiveCapabilities(self.endpoint, 0, {})

    def _parse_reply(self, cursor, text):
        return parse_mention_body(cursor, self.endpoint, text)

    def _render(self, cursor, body: MessageBody):
        return render_plan(
            body, self.endpoint, markdown=self.policy.markdown,
            max_chars=self.policy.max_chars, max_parts=self.policy.max_parts,
            max_bytes=self.policy.max_bytes,
            allowed_mentions=self.outbox.mention_authority(cursor, self.endpoint),
            paragraphs=True, paragraph_parts=1 if self.execution.handle.execution_kind == 'command' else None,
            math_mode="dollar_delimiters",
        )

    def _render_fragment(self, cursor, body):
        return render_plan(body, self.endpoint,
            markdown=self.policy.markdown, max_chars=self.policy.max_chars,
            max_parts=16, max_bytes=self.policy.max_bytes,
            allowed_mentions=self.outbox.mention_authority(cursor, self.endpoint),
            paragraphs=True, math_mode="dollar_delimiters")

    async def _long_reply(self, text, summarize, found):
        from .file_upload import FileUploadError

        head = await _summary(text, summarize)
        files = self._file_provider() if self._file_provider is not None else None
        if files is None:
            return head + "\n（回答太长，后面的发不出来；让我分几次说或者写成文件。）", None
        deadline_at, turn_id, generation = found
        handle = self.execution.handle
        try:
            enqueue = await files.send_bytes(
                endpoint=self.endpoint, requester=handle.actor, content=text.encode(),
                filename=OVERFLOW_FILENAME, logical_key="official-media:turn:" + handle.execution_id + ":reply",
                source_scope_key=handle.scope_key, expires_at=deadline_at,
                source_native_message_id=self.inbound.native_message_id,
                source_canonical_message_id=handle.canonical_message_id,
                turn_id=turn_id, source_generation=generation, defer=True,
            )
        except FileUploadError:
            return head + "\n（回答太长，完整内容的文件也没发出去；让我分几次说。）", None
        return head + f"\n（回答太长，完整内容在文件「{OVERFLOW_FILENAME}」里。）", enqueue

    async def recall(self, endpoint, native_message_id):
        self._endpoint(endpoint)
        rest = self._rest_provider() if callable(self._rest_provider) else None
        if rest is None:
            return False
        await rest.recall_message(endpoint.kind, endpoint.native_conversation_id, native_message_id)
        return True

    async def recall_own_message(self, canonical_id: int) -> dict[str, object]:
        import json
        from src.qq_official.errors import QQAPIError

        if type(canonical_id) is not int or canonical_id < 1:
            return {"ok": False, "code": "invalid_id", "error": "消息编号必须是正整数。"}

        def prepare():
            now = int(self._clock())
            with self.outbox.deliveries.transaction() as cursor:
                self.execution.current(cursor, now)
                row = cursor.execute(
                    """
                    SELECT m.canonical_message_id, m.direction, m.native_message_id,
                           m.occurred_at, m.raw_event_json,
                           q.native_message_id AS q_native, q.direction AS q_direction
                    FROM messages m
                    JOIN conversations c USING (conversation_id)
                    LEFT JOIN qq_official_messages q
                      ON q.canonical_message_id = m.canonical_message_id
                     AND q.account_key = ?
                     AND q.endpoint_key = ?
                    WHERE m.canonical_message_id = ?
                      AND m.source_endpoint_key = ?
                      AND m.canonical_message_id >= c.min_canonical_message_id
                    FOR UPDATE OF m
                    """,
                    (
                        self.execution.token.account_key,
                        self.endpoint.key,
                        canonical_id,
                        self.endpoint.key,
                    ),
                ).fetchone()
                if row is None:
                    return {"ok": False, "code": "not_found", "error": f"本会话里没有消息 #{canonical_id}。"}
                if row["direction"] != "outbound" or (row["q_direction"] is not None and row["q_direction"] != "outbound"):
                    return {"ok": False, "code": "forbidden", "error": "只能撤回你自己发出的消息，不能撤回别人的消息。"}
                try:
                    raw = json.loads(row["raw_event_json"] or "{}")
                except Exception:
                    raw = {}
                if isinstance(raw, dict) and raw.get("recalled") is True:
                    return {"ok": False, "code": "already_recalled", "error": f"消息 #{canonical_id} 已经撤回过了。"}
                sent_at = int(row["occurred_at"] or 0)
                if now - sent_at > 120:
                    return {"ok": False, "code": "expired", "error": "超过 2 分钟了，QQ 官方接口不再允许撤回。"}
                native_id = str(row["q_native"] or row["native_message_id"] or "").strip()
                if not native_id:
                    return {"ok": False, "code": "missing_native_id", "error": "该消息缺少平台消息 ID，无法撤回。"}
                return {"ok": True, "native_id": native_id}

        checked = await self._calls(prepare)
        if not checked.get("ok"):
            return checked
        rest = self._rest_provider() if callable(self._rest_provider) else None
        if rest is None:
            return {"ok": False, "code": "unavailable", "error": "当前连接暂不支持撤回消息。"}
        try:
            await rest.recall_message(self.endpoint.kind, self.endpoint.native_conversation_id, str(checked["native_id"]))
        except QQAPIError as err:
            return {"ok": False, "code": "platform_refused", "error": f"QQ 拒绝撤回（{err.code or err.category}）。"}

        def mark_recalled():
            now = int(self._clock())
            with self.outbox.deliveries.transaction() as cursor:
                row = cursor.execute(
                    "SELECT raw_event_json FROM messages WHERE canonical_message_id=? FOR UPDATE",
                    (canonical_id,),
                ).fetchone()
                if row is None:
                    return
                try:
                    raw = json.loads(row["raw_event_json"] or "{}")
                except Exception:
                    raw = {}
                if not isinstance(raw, dict):
                    raw = {}
                raw["recalled"] = True
                raw["recalled_at"] = now
                cursor.execute(
                    "UPDATE messages SET raw_event_json=? WHERE canonical_message_id=?",
                    (json.dumps(raw, ensure_ascii=False), canonical_id),
                )

        await self._calls(mark_recalled)
        return {"ok": True, "recalled": canonical_id}
