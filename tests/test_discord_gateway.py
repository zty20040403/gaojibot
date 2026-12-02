from __future__ import annotations

import asyncio
import time
import unittest
from unittest.mock import patch

from tests.fake_discord import FakeDiscord, message
from src.discord_api import GatewayClosed, GatewayConnection, GatewayError, GatewaySession, INTENTS


class DiscordGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fake = await FakeDiscord().__aenter__()
        self.events = asyncio.Queue()
        self.sessions = asyncio.Queue()
        self.task = None
        self.gateway = None
        self.random = patch("src.discord_api.gateway.random.uniform", return_value=0.01)
        self.random.start()

    async def asyncTearDown(self):
        if self.gateway:
            await self.gateway.stop()
        if self.task:
            await asyncio.wait_for(asyncio.gather(self.task, return_exceptions=True), 3)
        await self.fake.__aexit__()
        self.random.stop()

    async def start(self, session=None, callback=None):
        async def dispatch(event):
            await self.events.put(event)
        self.gateway = GatewayConnection(self.fake.token, session=session, on_session=self.sessions.put,
                                         gateway_url=self.fake.gateway_url)
        self.task = asyncio.create_task(self.gateway.run(callback or dispatch))

    async def get(self, queue):
        return await asyncio.wait_for(queue.get(), 3)

    async def ready(self):
        event = await self.get(self.events)
        session = await self.get(self.sessions)
        self.assertEqual(event.event_type, "READY")
        return session

    async def test_identify_heartbeat_dispatch_and_session(self):
        await self.start()
        session = await self.ready()
        identify = await self.get(self.fake.auth)
        self.assertEqual(identify["op"], 2)
        self.assertEqual(identify["d"]["token"], "TEST_BOT_TOKEN")
        self.assertEqual(identify["d"]["intents"], INTENTS)
        self.assertEqual(INTENTS, 37377)
        self.assertEqual(self.fake.ws_paths, [("/ws", {"v": "10", "encoding": "json"})])
        self.assertEqual(session.resume_gateway_url, self.fake.resume_url)
        for _ in range(3):
            self.assertEqual(await self.get(self.fake.heartbeats), session.seq)
        frame = await self.fake.emit("MESSAGE_CREATE", message())
        event = await self.get(self.events)
        saved = await self.get(self.sessions)
        self.assertEqual(event.data.content, "TEST_CONTENT")
        self.assertEqual(event.raw, frame)
        self.assertEqual(saved.seq, frame["s"])
        await self.fake.opcode(1)
        # The next server-requested/periodic heartbeat carries the observed seq.
        self.assertEqual(await self.get(self.fake.heartbeats), frame["s"])

    async def test_saved_session_resumes_and_replays_then_publishes_sequence(self):
        frame = await self.fake.emit("MESSAGE_CREATE", message())
        saved = GatewaySession("TEST_SESSION", 0, self.fake.resume_url)
        await self.start(saved)
        auth = await self.get(self.fake.auth)
        self.assertEqual(auth, {"op": 6, "d": {"token": "TEST_BOT_TOKEN", "session_id": "TEST_SESSION", "seq": 0}})
        self.assertEqual(self.fake.ws_paths[0][0], "/resume")
        replay = await self.get(self.events)
        self.assertEqual(replay.raw, frame)
        self.assertEqual((await self.get(self.sessions)).seq, frame["s"])
        self.assertEqual((await self.get(self.events)).event_type, "RESUMED")
        self.assertEqual((await self.get(self.sessions)).seq, frame["s"] + 1)

    async def test_op7_reconnects_with_resume(self):
        await self.start()
        saved = await self.ready()
        await self.get(self.fake.auth)
        await self.fake.opcode(7)
        resumed = await self.get(self.fake.auth)
        self.assertEqual(resumed["op"], 6)
        self.assertEqual(resumed["d"]["seq"], saved.seq)
        self.assertEqual((await self.get(self.events)).event_type, "RESUMED")

    async def test_resumable_op9_keeps_session(self):
        await self.start()
        saved = await self.ready()
        await self.get(self.fake.auth)
        await self.fake.opcode(9, True)
        resumed = await self.get(self.fake.auth)
        self.assertEqual(resumed["op"], 6)
        self.assertEqual(resumed["d"]["session_id"], saved.session_id)
        self.assertEqual((await self.get(self.events)).event_type, "RESUMED")

    async def test_nonresumable_op9_clears_session_and_identifies(self):
        await self.start(GatewaySession("TEST_SESSION", 0, self.fake.resume_url))
        self.assertEqual((await self.get(self.fake.auth))["op"], 6)
        self.assertEqual((await self.get(self.events)).event_type, "RESUMED")
        await self.get(self.sessions)
        await self.fake.opcode(9, False)
        self.assertIsNone(await self.get(self.sessions))
        self.assertEqual((await self.get(self.fake.auth))["op"], 2)
        await self.ready()

    async def test_identify_cooldown_is_interruptible_by_stop(self):
        await self.start()
        await self.ready()
        await self.get(self.fake.auth)
        await self.fake.opcode(9, False)
        self.assertIsNone(await self.get(self.sessions))
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(self.fake.auth.get(), 0.1)
        await self.gateway.stop()
        await asyncio.wait_for(self.task, 1)
        self.assertEqual(len(self.fake.ws_paths), 1)

    async def test_missed_ack_reconnects_and_does_not_extend_deadline(self):
        self.fake.ack_heartbeats = False
        await self.start()
        saved = await self.ready()
        await self.get(self.fake.auth)
        await self.get(self.fake.heartbeats)
        await self.fake.opcode(1)
        await self.get(self.fake.heartbeats)
        resumed = await self.get(self.fake.auth)
        self.assertEqual(resumed["op"], 6)
        self.assertEqual(resumed["d"]["seq"], saved.seq)
        self.fake.ack_heartbeats = True

    async def test_first_heartbeat_has_jitter(self):
        self.fake.heartbeat_interval_ms = 200
        with patch("src.discord_api.gateway.random.random", return_value=0.75):
            began = time.monotonic()
            await self.start()
            await self.get(self.fake.heartbeats)
            self.assertGreaterEqual(time.monotonic() - began, 0.14)

    async def test_dropped_connection_resumes_with_backoff(self):
        self.random.stop()
        with patch("src.discord_api.gateway.random.uniform", return_value=0.6) as jitter:
            await self.start()
            await self.ready()
            await self.get(self.fake.auth)
            began = time.monotonic()
            await self.fake.disconnect()
            self.assertEqual((await self.get(self.fake.auth))["op"], 6)
            self.assertGreaterEqual(time.monotonic() - began, 0.55)
            jitter.assert_called_with(0.5, 1)

    async def test_fatal_close_codes_end_listening(self):
        for code in (4004, 4010, 4011, 4012, 4013, 4014):
            with self.subTest(code=code):
                self.fake.fatal_code = code
                await self.start()
                with self.assertRaises(GatewayClosed) as caught:
                    await asyncio.wait_for(self.task, 3)
                self.assertEqual(caught.exception.code, code)
                self.assertEqual((await self.get(self.fake.auth))["op"], 2)
                self.assertTrue(self.fake.auth.empty())

    async def test_rejected_sequence_clears_session(self):
        await self.start(GatewaySession("TEST_SESSION", 0, self.fake.resume_url))
        await self.get(self.fake.auth)
        await self.get(self.events)
        await self.get(self.sessions)
        await self.fake.disconnect(4007)
        self.assertIsNone(await self.get(self.sessions))
        self.assertEqual((await self.get(self.fake.auth))["op"], 2)
        await self.ready()

    async def test_slow_callback_does_not_block_heartbeat_acks_or_advance_checkpoint(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def callback(event):
            if event.event_type == "MESSAGE_CREATE":
                entered.set()
                await release.wait()
            await self.events.put(event)
        await self.start(callback=callback)
        saved = await self.ready()
        await self.get(self.fake.auth)
        frame = await self.fake.emit("MESSAGE_CREATE", message())
        await asyncio.wait_for(entered.wait(), 3)
        for _ in range(5):
            await self.get(self.fake.heartbeats)
        self.assertEqual(self.gateway.session, saved)
        self.assertTrue(self.fake.auth.empty())
        release.set()
        await self.get(self.events)
        self.assertEqual((await self.get(self.sessions)).seq, frame["s"])

    async def test_callback_failure_stops_without_acknowledging_message(self):
        async def callback(event):
            if event.event_type == "MESSAGE_CREATE":
                raise RuntimeError("TEST_PERSISTENCE_FAILURE")
            await self.events.put(event)
        await self.start(callback=callback)
        saved = await self.ready()
        await self.fake.emit("MESSAGE_CREATE", message())
        with self.assertRaisesRegex(GatewayError, "dispatch callback failed"):
            await asyncio.wait_for(self.task, 3)
        self.assertEqual(self.gateway.session, saved)

    async def test_session_callback_failure_stops_without_publishing_session(self):
        async def fail_session(session):
            raise RuntimeError("TEST_SESSION_STORE_FAILURE")
        await self.start()
        self.gateway.on_session = fail_session
        with self.assertRaisesRegex(GatewayError, "session callback failed"):
            await asyncio.wait_for(self.task, 3)
        self.assertIsNone(self.gateway.session)

    async def test_queue_overflow_stops_without_advancing_blocked_dispatch(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def callback(event):
            if event.event_type == "MESSAGE_CREATE":
                entered.set()
                await release.wait()
            await self.events.put(event)
        await self.start(callback=callback)
        saved = await self.ready()
        await self.fake.emit("MESSAGE_CREATE", message())
        await asyncio.wait_for(entered.wait(), 3)
        for _ in range(65):
            await self.fake.emit("MESSAGE_CREATE", message())
        with self.assertRaisesRegex(GatewayError, "dispatch queue full"):
            await asyncio.wait_for(self.task, 3)
        self.assertEqual(self.gateway.session, saved)

    async def test_stop_from_callback_saves_session_and_shutdown_can_resume(self):
        async def callback(event):
            await self.events.put(event)
            await self.gateway.stop()
        await self.start(callback=callback)
        await asyncio.wait_for(self.task, 3)
        saved = self.gateway.session
        self.assertIsNotNone(saved)
        self.assertEqual(await self.get(self.fake.disconnected), 4000)
        await self.start(saved)
        await self.get(self.fake.auth)  # Initial Identify.
        self.assertEqual((await self.get(self.fake.auth))["op"], 6)

    async def test_cancellation_closes_socket_and_retains_session(self):
        await self.start()
        saved = await self.ready()
        self.task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await self.task
        self.assertEqual(self.gateway.session, saved)
        self.assertIsNone(self.gateway._socket)
