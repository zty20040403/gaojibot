"""In-process account index entries; all values are existing account instances."""
from dataclasses import dataclass
from typing import Any


@dataclass
class AccountServices:
    host: Any = None
    diagnostics: Any = None
    agent_service: Any = None
    background_service: Any = None
    file_service: Any = None
    media_service: Any = None
    vm_session: Any = None
    host_owner: Any = None
    group_login_allowed: Any = None


@dataclass
class AccountRuntime:
    adapter: Any
    delivery: Any
    services: AccountServices
