"""AI image generation: gemini-3.1-flash-image through agy, gpt-image-2.6 through cliproxy as fallback.

Both gateways expose OpenAI's /images/generations; agy refuses Gemini image models on /chat/completions.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import PurePosixPath
import secrets
import time

import httpx

from ..adapters.qq_official.image_formats import detect_image
from ..application.owned_sandbox import OwnedSandboxExecutor, workspace_path
from ..tool_images import ToolImage
from .owned_sandbox import enabled as sandbox_enabled
from .progress import enabled as progress_enabled
from .registry import FunctionTool
from .state import structured_tool_source

REQUEST_SECONDS = 90

GENERATE_IMAGE_TOOL = {
    "type": "function",
    "function": {
        "name": "generate_image",
        "description": (
            "调用 AI 出图模型（默认 gemini-3.1-flash-image，明确拒绝可换备用；审核、版权限制或结果未知不重试）根据描述生成图片（梗图、头像、插画等），"
            "保存到本会话容器 /work 下并附给你预览。确认画面无误后调用 send_image 发到当前会话。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "详细的画面描述（风格、主体、构图、文字内容等）。",
                },
                "path": {
                    "type": "string",
                    "description": "可选输出路径（位于 /work 下，例如 /work/generated/meme.png）；不填则自动命名。",
                },
            },
            "required": ["prompt"],
            "additionalProperties": False,
        },
    },
}


def _app_of(context):
    services = getattr(context, "services", None)
    return getattr(services, "context", services)


def _profile(context, provider: str):
    catalog = getattr(_app_of(context), "model_catalog", None)
    if catalog is None:
        return None
    return next((profile for profile in catalog.profiles if profile.provider == provider
                 and profile.configured and profile.base_url and profile.api_key), None)


def _routes(context):
    primary = os.environ.get("AI_IMAGE_GEN_MODEL", "").strip() or "gemini-3.1-flash-image"
    fallback = os.environ.get("AI_IMAGE_GEN_FALLBACK_MODEL", "").strip() or "gpt-image-2.6"
    # agy gets a second try: its accounts rotate, and Gemini now and then answers without a usable image.
    agy = _profile(context, "agy")
    return [(profile, model) for profile, model in ((agy, primary), (agy, primary), (_profile(context, "cliproxy"), fallback))
            if profile is not None]


def enabled(context) -> bool:
    return sandbox_enabled(context) and bool(_routes(context))


# Only fixed vocabulary is returned: arbitrary provider text can contain the request or credentials.
_RESTRICTED = (
    "content_policy_violation", "content_filter", "content policy", "safety system",
    "safety filter", "safety policy", "moderation", "copyright", "prohibited_content",
    "image_safety", "image_recitation", "recitation", "内容审核", "内容安全", "版权",
)
_CODES = frozenset({
    "content_policy_violation", "content_filter", "moderation_blocked", "safety",
    "image_safety", "prohibited_content", "recitation", "image_recitation",
    "copyright_violation", "responsibleaipolicyviolation", "insufficient_quota",
    "quota_exceeded", "resource_exhausted", "rate_limit_exceeded", "invalid_request_error",
})
_EXCERPTS = _RESTRICTED + (
    "quota exceeded", "insufficient quota", "exceeded your current quota",
    "rate limit exceeded", "high demand", "额度不足", "配额不足",
)


class ImageProviderError(RuntimeError):
    def __init__(self, response: httpx.Response, route: str):
        try:
            body = response.json()
        except ValueError:
            body = None
        error = body.get("error") if isinstance(body, dict) else None
        fields = error if isinstance(error, dict) else {"message": error}
        code = fields.get("code")
        if isinstance(code, str) and code.casefold() in _CODES:
            code = code.casefold()
        elif type(code) is not int or not 100 <= code <= 599:
            code = next((value.casefold() for value in (fields.get("type"), fields.get("status"))
                         if isinstance(value, str) and value.casefold() in _CODES), None)
        texts = [fields.get(key) for key in ("code", "type", "status", "message")]
        text = " ".join(value.casefold() for value in texts if isinstance(value, str))
        self.restricted = any(phrase in text for phrase in _RESTRICTED) or any(
            value in {"safety", "recitation", "responsibleaipolicyviolation"} for value in text.split()
        )
        message = fields.get("message")
        message = message.strip().casefold() if isinstance(message, str) else ""
        self.uncertain = response.status_code == 408 or (response.status_code >= 500 and not (
            message == "high demand" or "incomplete media response" in message
            or code in {"insufficient_quota", "quota_exceeded", "rate_limit_exceeded"}))
        excerpt = next((phrase for phrase in _EXCERPTS if phrase in message), None)
        details = [f"{route}_http_{response.status_code}"]
        if code is not None:
            details.append(f"code={code}")
        if excerpt:
            details.append(f"message={excerpt}")
        super().__init__(", ".join(details))


async def _generate(client: httpx.AsyncClient, base_url: str, api_key: str, model: str, prompt: str):
    resp = await client.post(
        f"{base_url.rstrip('/')}/images/generations",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={"model": model, "prompt": prompt, "n": 1},
    )
    if resp.status_code >= 400:
        raise ImageProviderError(resp, "images_api")
    data = resp.json()
    items = data.get("data") or []
    b64 = items[0].get("b64_json") if items and isinstance(items[0], dict) else None
    if not isinstance(b64, str) or not b64:
        raise RuntimeError("images_api_empty")
    raw = base64.b64decode(b64, validate=True)
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    return raw, int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)


def _ext_for_bytes(content: bytes) -> str:
    if content.startswith(b"\xff\xd8"):
        return ".jpg"
    if content[:6] in {b"GIF87a", b"GIF89a"}:
        return ".gif"
    return ".png"


async def execute(turn, arguments):
    if not enabled(turn.context):
        return json.dumps({"ok": False, "code": "unavailable", "error": "当前环境未配置出图服务或工作区沙盒。"}, ensure_ascii=False)
    prompt = str((arguments or {}).get("prompt") or "").strip()
    if not prompt or len(prompt) > 4000:
        return json.dumps({"ok": False, "code": "invalid_prompt", "error": "请提供 1–4000 字的画面描述。"}, ensure_ascii=False)

    raw_path = str((arguments or {}).get("path") or "").strip()
    if raw_path:
        try:
            rel_path = workspace_path(raw_path)
        except Exception:
            return json.dumps({"ok": False, "code": "invalid_path", "error": "path 必须是 /work 下的合法相对路径。"}, ensure_ascii=False)
    else:
        rel_path = f"generated/img_{int(time.time())}_{secrets.token_hex(3)}.png"

    errors = []
    raw_bytes = None
    async with httpx.AsyncClient(timeout=REQUEST_SECONDS, trust_env=False, follow_redirects=False) as client:
        for profile, used_model in _routes(turn.context):
            if errors and progress_enabled(turn.context):
                await turn.context.platform.progress.say("出图没成功，我再试一次。")
            try:
                async with asyncio.timeout(REQUEST_SECONDS):
                    raw_bytes, in_tokens, out_tokens = await _generate(client, profile.base_url, profile.api_key, used_model, prompt)
                break
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
                errors.append(f"{profile.provider}_image_error")
            except ImageProviderError as exc:
                errors.append(f"{profile.provider}_{exc}")
                if exc.restricted:
                    return json.dumps({"ok": False, "code": "generation_failed", "error": "; ".join(errors)}, ensure_ascii=False)
                if not exc.uncertain:
                    continue
                break
            except (TimeoutError, httpx.RequestError, ValueError, RuntimeError, AttributeError, TypeError):
                break
        else:
            return json.dumps({"ok": False, "code": "generation_failed", "error": "; ".join(errors)}, ensure_ascii=False)
    if not raw_bytes:
        return json.dumps({"ok": False, "code": "generation_unknown", "error": "; ".join([*errors, "出图结果未知，请勿自动重试。"])}, ensure_ascii=False)

    ext = _ext_for_bytes(raw_bytes)
    p_obj = PurePosixPath(rel_path)
    if p_obj.suffix.lower() not in ({'.jpg', '.jpeg'} if ext == '.jpg' else {ext}):
        rel_path = str(p_obj.with_suffix(ext))

    mime = detect_image(raw_bytes, PurePosixPath(rel_path).name)
    executor: OwnedSandboxExecutor = turn.context.agent_executor
    sid = await executor._ensure_workspace()
    await executor._call(executor.sandbox_manager.write_file, executor.owner, sid, rel_path, raw_bytes, allow_large=True)

    app = _app_of(turn.context)
    source = structured_tool_source(turn.context)
    usage_store = getattr(app, "usage_store", None)
    db_call = getattr(app, "db_call", None)
    if usage_store is not None and source is not None and callable(db_call):
        await db_call(usage_store.record, scope_key=source.scope.key, source="image_gen", provider=profile.provider,
                      model=used_model, input_tokens=in_tokens, output_tokens=out_tokens)

    b64 = base64.b64encode(raw_bytes).decode("ascii")
    meta = json.dumps({"ok": True, "path": f"/work/{rel_path}", "model": used_model, "mime": mime,
                       "bytes": len(raw_bytes), "hint": "图片已保存到容器，确认无误后调用 send_image 发送到当前会话。"}, ensure_ascii=False)
    return ToolImage(meta, f"data:{mime};base64,{b64}")


HANDLERS = (FunctionTool(GENERATE_IMAGE_TOOL, enabled, execute, platform_neutral=True),)
