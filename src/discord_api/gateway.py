"""Single-shard Discord gateway v10 (JSON, uncompressed).

Callbacks persist dispatches before returning. Only then is the resume point
published. Slow persistence never blocks heartbeat ACK processing; application
queues, deduplication and storage belong to the caller.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import logging
import random
import sys
import time

import aiohttp

from .errors import GatewayClosed, GatewayError
from .events import Dispatch, parse_dispatch

INTENTS = (1 << 0) | (1 << 9) | (1 << 12) | (1 << 15)
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class GatewaySession:
    session_id: str
    seq: int
    resume_gateway_url: str


class _Reconnect(Exception):
    def __init__(self, *, clear: bool = False, delay: float = 0):
        self.clear, self.delay = clear, delay


class GatewayConnection:
    def __init__(self, token: str, *, session: GatewaySession | None = None,
                 on_session: Callable[[GatewaySession | None], Awaitable[None]],
                 gateway_url: str = "wss://gateway.discord.gg"):
        self._token = token
        self.session = session
        self.on_session = on_session
        self.gateway_url = gateway_url
        self._stop = asyncio.Event()
        self._socket: aiohttp.ClientWebSocketResponse | None = None
        self._worker: asyncio.Task | None = None
        self._next_identify = 0.0
        self._sequence: int | None = session.seq if session else None
        self._awaiting_ack = False
        self._ack_deadline = 0.0
        self._ready_at = 0.0

    async def stop(self) -> None:
        self._stop.set()
        if self._socket is not None and asyncio.current_task() is not self._worker:
            # Normal 1000/1001 closes invalidate Discord's resumable session.
            await self._socket.close(code=4000)

    async def _pause(self, delay: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=max(0, delay))
        except TimeoutError:
            pass

    async def _save_session(self, session: GatewaySession | None) -> None:
        try:
            await self.on_session(session)
        except Exception as exc:
            raise GatewayError("Discord session callback failed") from exc
        self.session = session

    async def _heartbeat(self, ws, interval: float) -> None:
        await asyncio.sleep(random.random() * interval)
        while True:
            if self._awaiting_ack:
                delay = self._ack_deadline - time.monotonic()
                if delay <= 0:
                    raise GatewayClosed(1006)
                await asyncio.sleep(delay)
                continue
            await self._send_heartbeat(ws, interval)
            await asyncio.sleep(interval)

    async def _send_heartbeat(self, ws, interval: float) -> None:
        if not self._awaiting_ack:
            self._awaiting_ack = True
            self._ack_deadline = time.monotonic() + interval
        await ws.send_json({"op": 1, "d": self._sequence})

    async def _dispatch(self, queue: asyncio.Queue, on_dispatch) -> None:
        while not self._stop.is_set():
            frame = await queue.get()
            event = parse_dispatch(frame)
            try:
                await on_dispatch(event)
            except Exception as exc:
                raise GatewayError("Discord dispatch callback failed") from exc
            if event.event_type == "READY":
                body = frame["d"]
                session = GatewaySession(body["session_id"], event.seq, body["resume_gateway_url"])
            else:
                session = GatewaySession(self.session.session_id, event.seq, self.session.resume_gateway_url)
            await self._save_session(session)
            if event.event_type in {"READY", "RESUMED"}:
                self._ready_at = time.monotonic()

    async def _receive(self, ws, queue: asyncio.Queue, interval: float) -> None:
        while not self._stop.is_set():
            frame = await self._read(ws)
            op = frame["op"]
            if op == 0:
                self._sequence = frame["s"]
                try:
                    queue.put_nowait(frame)
                except asyncio.QueueFull:
                    raise GatewayError("Discord dispatch queue full; resume from saved session") from None
            elif op == 11:
                self._awaiting_ack = False
            elif op == 1:
                await self._send_heartbeat(ws, interval)
            elif op == 7:
                raise _Reconnect()
            elif op == 9:
                raise _Reconnect(clear=not frame["d"], delay=random.uniform(1, 5))

    async def _read(self, ws) -> dict:
        message = await ws.receive()
        if message.type == aiohttp.WSMsgType.TEXT:
            return message.json()
        raise GatewayClosed(ws.close_code or 1006)

    async def _connect(self, client, on_dispatch) -> None:
        url = self.session.resume_gateway_url if self.session else self.gateway_url
        # Never follow an upgrade redirect before sending the credential.
        async with client.ws_connect(url, params={"v": "10", "encoding": "json"}, compress=0) as ws:
            self._socket = ws
            try:
                async with asyncio.timeout(30):
                    hello = await self._read(ws)
                if hello["op"] != 10:
                    raise GatewayError("Discord gateway expected Hello")
                interval = hello["d"]["heartbeat_interval"] / 1000
                self._awaiting_ack = False
                self._sequence = self.session.seq if self.session else None
                if self.session:
                    await ws.send_json({"op": 6, "d": {
                        "token": self._token, "session_id": self.session.session_id, "seq": self.session.seq,
                    }})
                else:
                    self._next_identify = time.monotonic() + 5
                    await ws.send_json({"op": 2, "d": {
                        "token": self._token, "intents": INTENTS,
                        "properties": {"os": sys.platform, "browser": "gaoji", "device": "gaoji"},
                    }})
                queue = asyncio.Queue(maxsize=64)
                self._worker = asyncio.create_task(self._dispatch(queue, on_dispatch))
                tasks = (self._worker, asyncio.create_task(self._receive(ws, queue, interval)),
                         asyncio.create_task(self._heartbeat(ws, interval)))
                try:
                    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for task in tasks:
                        if task in done:
                            await task
                finally:
                    for task in tasks:
                        task.cancel()
                    outcomes = await asyncio.gather(*tasks, return_exceptions=True)
                    self._worker = None
                    # A simultaneous disconnect must not mask failed persistence.
                    if isinstance(outcomes[0], Exception):
                        raise outcomes[0]
            finally:
                # Leave a resumable session on stop/cancellation/reconnect.
                await ws.close(code=4000)
                self._socket = None

    async def run(self, on_dispatch: Callable[[Dispatch], Awaitable[None]]) -> None:
        """Run until stop/cancellation or a fatal protocol/callback error.

        Unknown dispatch types still reach the callback with raw data and advance
        the session, but have no parsed data. Session callbacks also receive None
        when Discord requires a fresh Identify.
        """
        self._stop.clear()
        attempt = 0
        trace = aiohttp.TraceConfig()

        async def reject_redirect(*args):
            raise GatewayError("Discord gateway redirects are not allowed")

        trace.on_request_redirect.append(reject_redirect)
        async with aiohttp.ClientSession(trust_env=False, trace_configs=[trace]) as client:
            while not self._stop.is_set():
                if self.session is None:
                    await self._pause(self._next_identify - time.monotonic())
                    if self._stop.is_set():
                        break
                self._ready_at = 0
                try:
                    await self._connect(client, on_dispatch)
                    if self._stop.is_set():
                        break
                    delay = 0.0
                except _Reconnect as signal:
                    if signal.clear:
                        await self._save_session(None)
                    delay = signal.delay
                except GatewayClosed as exc:
                    if self._stop.is_set():
                        break
                    if exc.code == 4004 or 4010 <= exc.code <= 4014:
                        raise
                    if exc.code in {1000, 1001, 4007, 4009}:
                        await self._save_session(None)
                    delay = -1
                except (aiohttp.ClientError, TimeoutError, OSError):
                    delay = -1
                if self._stop.is_set():
                    break
                if self._ready_at and time.monotonic() - self._ready_at >= 60:
                    attempt = 0
                if delay < 0:
                    delay = min(60, 2 ** min(attempt, 6)) * random.uniform(0.5, 1)
                    attempt += 1
                logger.warning("Discord gateway reconnecting: delay=%.2f", delay)
                await self._pause(delay)
