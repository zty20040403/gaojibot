"""Discord REST v10, with shared route buckets and explicit 429 retries only."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
import json
import time

import httpx

from .errors import DiscordAPIError
from .events import Guild, GuildSummary, Message, User, parse_channel, parse_guild, parse_message, parse_user


@dataclass(frozen=True)
class Upload:
    filename: str
    data: bytes = field(repr=False)
    content_type: str = "application/octet-stream"
    description: str | None = None


@dataclass
class _Bucket:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    remaining: int | None = None
    reset_at: float = 0


class RestClient:
    def __init__(self, token: str, *, base_url: str = "https://discord.com/api/v10"):
        self._token = token
        self.base_url = base_url.rstrip("/")
        self._client = httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=30)
        self._routes: dict[tuple[str, str], _Bucket] = {}
        self._buckets: dict[tuple[str, str], _Bucket] = {}
        self._global_until = 0.0

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _request(self, method: str, path: str, route: str, major: str = "", *,
                       payload: dict | None = None, uploads: tuple[Upload, ...] = (),
                       params: dict | None = None):
        key = (method + " " + route, major)
        while True:
            bucket = self._routes.setdefault(key, _Bucket())
            async with bucket.lock:
                if self._routes[key] is not bucket:
                    continue
                while True:
                    until = max(self._global_until, bucket.reset_at if bucket.remaining == 0 else 0)
                    delay = until - time.monotonic()
                    if delay <= 0:
                        break
                    await asyncio.sleep(delay)
                options = {"json": payload} if payload is not None else {}
                if uploads:
                    options = {"files": [
                        ("payload_json", (None, json.dumps(payload), "application/json")),
                        *((f"files[{i}]", (upload.filename, upload.data, upload.content_type))
                          for i, upload in enumerate(uploads)),
                    ]}
                # A total deadline, not just httpx's per-read idle timeout.
                async with asyncio.timeout(30):
                    response = await self._client.request(
                        method, self.base_url + path, params=params,
                        headers={"Authorization": "Bot " + self._token}, **options,
                    )
                headers = response.headers
                if "X-RateLimit-Bucket" in headers:
                    identity = (headers["X-RateLimit-Bucket"], major)
                    shared = self._buckets.setdefault(identity, bucket)
                    self._routes[key] = shared
                else:
                    shared = bucket
                if "X-RateLimit-Remaining" in headers:
                    shared.remaining = int(headers["X-RateLimit-Remaining"])
                if "X-RateLimit-Reset-After" in headers:
                    shared.reset_at = time.monotonic() + float(headers["X-RateLimit-Reset-After"])
                if response.status_code == 429:
                    data = response.json()
                    until = time.monotonic() + data["retry_after"]
                    if data.get("global", False):
                        self._global_until = max(self._global_until, until)
                    else:
                        shared.remaining = 0
                        shared.reset_at = max(shared.reset_at, until)
                    continue
                if not 200 <= response.status_code < 300:
                    code = None
                    if response.headers.get("Content-Type", "").startswith("application/json"):
                        code = response.json().get("code")
                    raise DiscordAPIError(response.status_code, code, key[0])
                return response.json() if response.content else None

    async def current_user(self) -> User:
        """Call before starting the gateway: a rejected token must stop startup."""
        return parse_user(await self._request("GET", "/users/@me", "/users/@me"))

    async def guilds(self) -> tuple[GuildSummary, ...]:
        result = []
        after = None
        while True:
            params = {"limit": 200}
            if after is not None:
                params["after"] = after
            page = await self._request("GET", "/users/@me/guilds", "/users/@me/guilds", params=params)
            result.extend(GuildSummary(item["id"], item["name"]) for item in page)
            if len(page) < 200:
                return tuple(result)
            after = page[-1]["id"]

    async def guild(self, guild_id: str) -> Guild:
        """A startup snapshot, including roles and channels (also after Resume)."""
        guild = parse_guild(await self._request("GET", f"/guilds/{guild_id}", "/guilds/{guild_id}", guild_id))
        channels = await self._request("GET", f"/guilds/{guild_id}/channels", "/guilds/{guild_id}/channels", guild_id)
        return replace(guild, channels=tuple(parse_channel(item) for item in channels))

    async def channel_messages(self, channel_id: str, *, after: str) -> list[dict]:
        """At most 100 raw messages after `after`, in Discord's order; read-back sorts them."""
        return await self._request("GET", f"/channels/{channel_id}/messages", "/channels/{channel_id}/messages",
                                   channel_id, params={"after": after, "limit": 100})

    async def guild_member(self, guild_id: str, user_id: str) -> dict:
        return await self._request("GET", f"/guilds/{guild_id}/members/{user_id}",
                                   "/guilds/{guild_id}/members/{user_id}", guild_id)

    async def create_message(self, channel_id: str, content: str, *, nonce: str,
                             allowed_mentions: dict, reply_to: str | None = None,
                             attachments: tuple[Upload, ...] = ()) -> Message:
        """Nonce is caller-owned and stable for this logical message part.

        Discord deduplicates it per author for a few minutes, not permanently.
        Transport failures propagate without automatic replay.
        """
        payload = {"content": content, "nonce": nonce, "enforce_nonce": True,
                   "allowed_mentions": allowed_mentions}
        if reply_to is not None:
            payload["message_reference"] = {"message_id": reply_to, "fail_if_not_exists": False}
        if attachments:
            payload["attachments"] = [
                {"id": i, "filename": upload.filename,
                 **({"description": upload.description} if upload.description is not None else {})}
                for i, upload in enumerate(attachments)
            ]
        result = await self._request("POST", f"/channels/{channel_id}/messages", "/channels/{channel_id}/messages",
                                     channel_id, payload=payload, uploads=attachments)
        return parse_message(result)

    async def delete_message(self, channel_id: str, message_id: str) -> None:
        await self._request("DELETE", f"/channels/{channel_id}/messages/{message_id}",
                            "/channels/{channel_id}/messages/{message_id}", channel_id)

    async def trigger_typing(self, channel_id: str) -> None:
        await self._request("POST", f"/channels/{channel_id}/typing", "/channels/{channel_id}/typing", channel_id)

    async def download_attachment(self, url: str) -> bytes:
        """Fetch the signed attachment URL; never send the bot token to the CDN."""
        async with asyncio.timeout(30):
            response = await self._client.get(url)
        if not 200 <= response.status_code < 300:
            raise DiscordAPIError(response.status_code, None, "attachment")
        return response.content
