"""Host-only Discord account configuration."""
from __future__ import annotations

import os
import stat
from dataclasses import dataclass, field
from typing import Mapping

from ...platform_types import AccountKey


class DiscordConfigurationError(ValueError):
    """Safe diagnostic without credential values or paths."""


@dataclass(frozen=True)
class LoadedDiscordConfig:
    account: AccountKey
    token: str = field(repr=False)
    owner_user_ids: tuple[str, ...] = field(repr=False)


@dataclass(frozen=True)
class DiscordConfig:
    enabled: bool = False
    token_file: str = field(default="", repr=False)
    app_id: str = field(default="", repr=False)
    environment: str = "production"
    owner_user_ids: tuple[str, ...] = field(default=(), repr=False)

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> DiscordConfig:
        enabled = env.get("AI_DISCORD_ENABLED", "false").strip().lower()
        if enabled in {"", "false", "0", "no", "off"}:
            return cls()
        if enabled not in {"true", "1", "yes", "on"}:
            raise DiscordConfigurationError("Invalid Discord enabled switch")
        owners = tuple(dict.fromkeys(part.strip() for part in
                                    env.get("AI_DISCORD_OWNER_USER_IDS", "").split(",") if part.strip()))
        return cls(True, env.get("AI_DISCORD_TOKEN_FILE", ""), env.get("AI_DISCORD_APP_ID", ""),
                   env.get("AI_DISCORD_ENVIRONMENT", "production"), owners)

    def load(self) -> LoadedDiscordConfig | None:
        if not self.enabled:
            return None
        try:
            account = AccountKey("discord", self.app_id, self.environment)
            if not self.token_file:
                raise ValueError
            flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(self.token_file, flags)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_mode & stat.S_IROTH:
                    raise ValueError
                raw = stream.read(16385)
            if len(raw) > 16384:
                raise ValueError
            token = raw.decode("utf-8").strip()
            if not token or any(c.isspace() for c in token):
                raise ValueError
            return LoadedDiscordConfig(account, token, self.owner_user_ids)
        except (OSError, UnicodeError, ValueError):
            raise DiscordConfigurationError("Invalid Discord protected account configuration") from None
