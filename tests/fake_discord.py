"""Local Discord REST/websocket fixture. It never contacts Discord."""
from __future__ import annotations

import asyncio
from collections import defaultdict, deque
import json
import time

from aiohttp import WSMsgType, web


USER = {"id": "TEST_USER", "username": "TEST_USERNAME", "global_name": "TEST_DISPLAY"}
BOT = {"id": "TEST_BOT", "username": "TEST_BOT_NAME", "bot": True}
ROLE = {"id": "TEST_ROLE", "name": "TEST_ROLE_NAME", "permissions": "8", "tags": {"bot_id": "TEST_BOT"}}
CHANNEL = {"id": "TEST_CHANNEL", "guild_id": "TEST_GUILD", "name": "TEST_CHANNEL_NAME", "type": 0}
GUILD = {"id": "TEST_GUILD", "name": "TEST_GUILD_NAME", "owner_id": "TEST_OWNER", "roles": [ROLE]}


def message(**changes):
    return {"id": "TEST_MESSAGE", "channel_id": "TEST_CHANNEL", "guild_id": "TEST_GUILD",
            "author": USER.copy(), "content": "TEST_CONTENT", "timestamp": "2026-12-01T00:00:00+00:00",
            "type": 0, "mentions": [], "mention_roles": [], "mention_everyone": False,
            "attachments": [], **changes}


class FakeDiscord:
    token = "TEST_BOT_TOKEN"

    def __init__(self):
        self.heartbeat_interval_ms = 40
        self.ack_heartbeats = True
        self.fatal_code = None
        self.auth = asyncio.Queue()
        self.heartbeats = asyncio.Queue()
        self.disconnected = asyncio.Queue()
        self.frames = []
        self.connections = set()
        self.ws_paths = []
        self.requests = []
        self.responses = defaultdict(deque)
        self.drop_response = False
        self.seq = 0
        self.session_id = "TEST_SESSION"
        self.events = []
        self.runner = None

    async def __aenter__(self):
        app = web.Application()
        app.router.add_get("/ws", self._websocket)
        app.router.add_get("/resume", self._websocket)
        app.router.add_get("/attachment", self._attachment)
        app.router.add_route("*", "/api/v10/{path:.*}", self._rest)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.origin = f"http://127.0.0.1:{port}"
        self.base_url = self.origin + "/api/v10"
        self.gateway_url = f"ws://127.0.0.1:{port}/ws"
        self.resume_url = f"ws://127.0.0.1:{port}/resume"
        return self

    async def __aexit__(self, *exc):
        for ws in list(self.connections):
            await ws.close()
        await self.runner.cleanup()

    async def emit(self, kind, data):
        self.seq += 1
        frame = {"op": 0, "t": kind, "s": self.seq, "d": data}
        self.events.append(frame)
        for ws in list(self.connections):
            await ws.send_json(frame)
        return frame

    async def opcode(self, op, data=None):
        for ws in list(self.connections):
            await ws.send_json({"op": op, "d": data})

    async def disconnect(self, code=4000):
        for ws in list(self.connections):
            await ws.close(code=code)

    async def _websocket(self, request):
        self.ws_paths.append((request.path, dict(request.query)))
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.connections.add(ws)
        await ws.send_json({"op": 10, "d": {"heartbeat_interval": self.heartbeat_interval_ms}})
        try:
            async for incoming in ws:
                if incoming.type != WSMsgType.TEXT:
                    continue
                frame = incoming.json()
                self.frames.append(frame)
                op, data = frame["op"], frame["d"]
                if op in (2, 6):
                    self.auth.put_nowait(frame)
                    if data["token"] != self.token:
                        await ws.close(code=4004)
                        break
                    if self.fatal_code:
                        await ws.close(code=self.fatal_code)
                        break
                    if op == 2:
                        self.seq += 1
                        await ws.send_json({"op": 0, "t": "READY", "s": self.seq, "d": {
                            "user": BOT, "session_id": self.session_id,
                            "resume_gateway_url": self.resume_url, "guilds": [{"id": "TEST_GUILD"}],
                        }})
                    else:
                        for event in self.events:
                            if event["s"] > data["seq"]:
                                await ws.send_json(event)
                        self.seq += 1
                        await ws.send_json({"op": 0, "t": "RESUMED", "s": self.seq, "d": {}})
                elif op == 1:
                    self.heartbeats.put_nowait(data)
                    if self.ack_heartbeats:
                        await ws.send_json({"op": 11, "d": None})
        finally:
            self.connections.discard(ws)
            self.disconnected.put_nowait(ws.close_code)
        return ws

    async def _attachment(self, request):
        self.download_auth = request.headers.get("Authorization")
        return web.Response(body=b"TEST_ATTACHMENT_DATA")

    async def _rest(self, request):
        path = "/" + request.match_info["path"]
        payload, files = None, {}
        if request.content_type == "multipart/form-data":
            reader = await request.multipart()
            async for part in reader:
                if part.name == "payload_json":
                    payload = json.loads(await part.text())
                else:
                    files[part.name] = (part.filename, part.headers.get("Content-Type"), bytes(await part.read()))
        elif request.can_read_body:
            payload = await request.json()
        self.requests.append({"method": request.method, "path": path, "payload": payload,
                              "files": files, "at": time.monotonic(), "query": dict(request.query)})
        if request.headers.get("Authorization") != "Bot " + self.token:
            return web.json_response({"code": 0, "message": "TEST_UNAUTHORIZED"}, status=401)
        if self.drop_response:
            self.drop_response = False
            request.transport.close()
            return web.Response()
        scripted = self.responses[(request.method, path)]
        if scripted:
            status, data, headers = scripted.popleft()
            if data is None:
                return web.Response(status=status, headers=headers)
            return web.json_response(data, status=status, headers=headers)
        if path == "/users/@me":
            return web.json_response(BOT)
        if path == "/users/@me/guilds":
            return web.json_response([{"id": GUILD["id"], "name": GUILD["name"]}])
        if path == "/guilds/TEST_GUILD":
            return web.json_response(GUILD)
        if path == "/guilds/TEST_GUILD/channels":
            return web.json_response([CHANNEL])
        if path.endswith("/messages") and request.method == "GET":
            return web.json_response([])
        if path.startswith("/guilds/TEST_GUILD/members/"):
            return web.json_response({"user": {**USER, "id": path.rsplit("/", 1)[1]}, "nick": None, "roles": []})
        if path.endswith("/messages") and request.method == "POST":
            return web.json_response(message(id=f"TEST_SENT_{len(self.requests)}", channel_id=path.split('/')[2],
                                             author=BOT, content=payload["content"], nonce=payload["nonce"]))
        return web.Response(status=204)
