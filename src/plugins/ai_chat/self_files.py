"""Per-conversation promises (promises.md) with a host mirror and container git sync.

Reads use the per-scope mirror under AI_STATE_DIR without waking containers.
Writes sync and commit promises.md into the /work/.gaoji/self/ git repo.
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import time

MAX_PROMISES_IN_TURN = 5


def scope_digest(scope_key: str) -> str:
    return hashlib.sha256(scope_key.encode("utf-8")).hexdigest()[:24]


@dataclass(frozen=True)
class PromiseItem:
    promise_id: str
    due_at: int
    due_iso: str
    who: str
    what: str
    done: bool = False
    unit_name: str = ""

    def format_line(self) -> str:
        mark = "x" if self.done else " "
        unit = f" | unit:{self.unit_name}" if self.unit_name else ""
        return f"- [{mark}] `{self.promise_id}` | due:{self.due_at} ({self.due_iso}) | {self.who or '群友'} | {self.what}{unit}"


_PROMISE_LINE_RE = re.compile(
    r"^-\s*\[([ xX])\]\s*`([a-z0-9_-]+)`\s*\|\s*due:(\d+)\s*\(([^)]*)\)\s*\|\s*([^|]*?)\s*\|\s*(.+?)(?:\s*\|\s*unit:([^\s|]+))?\s*$"
)


def parse_promises(text: str) -> list[PromiseItem]:
    items: list[PromiseItem] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        match = _PROMISE_LINE_RE.match(line)
        if not match:
            continue
        items.append(
            PromiseItem(
                promise_id=match.group(2),
                due_at=int(match.group(3)),
                due_iso=match.group(4).strip(),
                who=match.group(5).strip(),
                what=match.group(6).strip(),
                done=match.group(1).lower() == "x",
                unit_name=(match.group(7) or "").strip(),
            )
        )
    return items


def render_promises(items: list[PromiseItem]) -> str:
    header = "# 承诺清单\n\n"
    return header + "\n".join(item.format_line() for item in items) + ("\n" if items else "")


_CONTAINER_SYNC_SCRIPT = """
import base64, json, os, subprocess, sys, time
from pathlib import Path

payload = json.loads(sys.stdin.read())
root = Path('/work/.gaoji/self')
deadline = time.monotonic() + 25

def git(*args, allowed=(0,)):
    try:
        rc = subprocess.run(['git', '-C', str(root), *args], timeout=max(0, deadline - time.monotonic())).returncode
    except subprocess.TimeoutExpired:
        sys.exit('git ' + args[0] + ' timed out')
    if rc not in allowed:
        sys.exit('git ' + args[0] + ' failed')
    return rc

root.mkdir(parents=True, exist_ok=True)
if not (root / '.git').exists():
    git('init', '-q')
    git('config', 'user.name', 'gaoji')
    git('config', 'user.email', 'gaoji@localhost')

for rel, b64 in (payload.get('writes') or {}).items():
    p = (root / rel).resolve()
    if root.resolve() not in p.parents:
        continue
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name('.' + p.name + '.tmp')
    tmp.write_bytes(base64.b64decode(b64))
    os.replace(tmp, p)

msg = payload.get('message') or 'update self'
git('add', '--', 'promises.md')
if git('diff', '--cached', '--quiet', allowed=(0, 1)) == 1:
    git('commit', '-q', '-m', msg)
"""


class SelfFilesStore:
    """Host mirror and container git sync for per-conversation promises."""

    def __init__(self, state_dir: str | Path, *, logger=None) -> None:
        self.base_dir = Path(state_dir) / "self"
        self.logger = logger
        self._bg_tasks: set[asyncio.Task] = set()

    def scope_dir(self, scope_key: str) -> Path:
        return self.base_dir / scope_digest(scope_key)

    def _safe_read(self, path: Path) -> str:
        try:
            if not path.is_file() or path.is_symlink():
                return ""
            return path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return ""

    def _atomic_write(self, path: Path, content: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, path)

    def read_promises(self, scope_key: str) -> list[PromiseItem]:
        raw = self._safe_read(self.scope_dir(scope_key) / "promises.md")
        return parse_promises(raw)

    def write_promises(self, scope_key: str, items: list[PromiseItem]) -> tuple[str, str]:
        rendered = render_promises(items)
        self._atomic_write(self.scope_dir(scope_key) / "promises.md", rendered)
        return "promises.md", rendered

    def relevant_promises(
        self,
        scope_key: str,
        *,
        query_text: str = "",
        now: int | None = None,
        limit: int = MAX_PROMISES_IN_TURN,
    ) -> list[PromiseItem]:
        current = int(time.time()) if now is None else int(now)
        open_items = [item for item in self.read_promises(scope_key) if not item.done]
        if not open_items:
            return []
        tokens = {tok for tok in re.split(r"\s+", query_text.strip().casefold()) if len(tok) >= 2}
        scored: list[tuple[int, int, PromiseItem]] = []
        for item in open_items:
            due_soon = 0 if item.due_at <= current + 86400 else 1
            topic_hit = 0
            hay = f"{item.who} {item.what}".casefold()
            if tokens and any(tok in hay for tok in tokens):
                topic_hit = -1
            if due_soon == 0 or topic_hit < 0 or item.due_at <= current:
                scored.append((topic_hit, item.due_at, item))
        scored.sort(key=lambda entry: (entry[0], entry[1]))
        return [entry[2] for entry in scored[:limit]]

    # --- Container git sync ---

    async def sync_to_container(
        self,
        sandbox_manager,
        owner: str,
        *,
        writes: dict[str, str] | None = None,
        commit_message: str = "update self",
        ensure_started: bool = False,
    ) -> bool:
        if sandbox_manager is None or not owner:
            return False
        try:
            sandboxes = await sandbox_manager.list_owned(owner)
            default_sb = next((sb for sb in sandboxes if sb.get("purpose") == "conversation"), None)
            if default_sb is None:
                if not ensure_started:
                    return False
                default_sb = await sandbox_manager.ensure_default(owner)
            sid = str(default_sb["id"])
            if not ensure_started and not await sandbox_manager._running(sid):
                return False
            if ensure_started and not await sandbox_manager._running(sid):
                await sandbox_manager.start(owner, sid)
            payload = {
                "writes": {
                    rel: base64.b64encode(content.encode("utf-8")).decode("ascii")
                    for rel, content in (writes or {}).items()
                },
                "message": commit_message,
            }
            code, _, err = await sandbox_manager._guest_exec_raw(
                sid,
                "/run/current-system/sw/bin/python3",
                ["-c", _CONTAINER_SYNC_SCRIPT],
                timeout=30,
                input_bytes=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            )
            if code != 0 and self.logger is not None:
                self.logger.warning("self git sync failed sid=%s err=%s", sid, err.decode("utf-8", "replace")[:200])
            return code == 0
        except Exception as exc:
            if self.logger is not None:
                self.logger.warning("self git sync skipped owner=%s error=%s", owner, type(exc).__name__)
            return False

    def schedule_sync(
        self,
        sandbox_manager,
        owner: str,
        *,
        writes: dict[str, str] | None = None,
        commit_message: str = "update self",
    ) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(
            self.sync_to_container(
                sandbox_manager,
                owner,
                writes=writes,
                commit_message=commit_message,
                ensure_started=False,
            )
        )
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
