"""Both platform sends accepted by local fakes stay unknown after SIGKILL."""
import asyncio
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from tests import test_two_platforms_runtime as both
from tests.fake_discord import FakeDiscord
from tests.fake_platform import FakePlatform
from tests.postgres_fixture import isolated_postgres_for_test


class BlockedQQ(FakePlatform):
    def __init__(self, release):
        super().__init__()
        self.release = release
        self.accepted = asyncio.Event()

    async def _send(self, request):
        response = await super()._send(request)
        self.response_text = response.text
        self.accepted.set()
        await self.release.wait()
        return response


class BlockedDiscord(FakeDiscord):
    def __init__(self, release):
        super().__init__()
        self.release = release
        self.accepted = asyncio.Event()

    async def _rest(self, request):
        response = await super()._rest(request)
        if request.method == 'POST' and request.path.endswith('/messages'):
            self.accepted.set()
            await self.release.wait()
        return response


async def worker(config_path):
    config = json.loads(Path(config_path).read_text())
    async with both.application(config, both.reply):
        (Path(config['root']) / 'TEST_READY').touch()
        await asyncio.Event().wait()


class UnknownCrashTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.database = isolated_postgres_for_test(self)
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def rows(self, sql, args=()):
        connection = self.database.store_connection()
        try:
            return [dict(row) for row in connection.execute(sql, args).fetchall()]
        finally:
            connection.close()

    async def wait(self, predicate, timeout=30):
        async with asyncio.timeout(timeout):
            while not predicate():
                await asyncio.sleep(.03)

    async def test_unknown_sends_on_both_platforms_are_not_replayed_after_sigkill(self):
        release = asyncio.Event()
        async with BlockedQQ(release) as qq, BlockedDiscord(release) as discord:
            qq.proactive_allowed[('user', both.NATIVE)] = True
            config = both.configuration(self.root, self.database, qq, discord)
            path = both.private(self.root / 'TEST_CONFIG', json.dumps(config))
            with (self.root / 'TEST_CHILD_LOG').open('w') as log:
                process = await asyncio.create_subprocess_exec(sys.executable, '-m',
                    'tests.test_two_platforms_unknown_crash', '--worker', path,
                    env={k: v for k, v in os.environ.items() if k not in {'AI_POSTGRES_DSN', 'AI_POSTGRES_SCHEMA'}},
                    cwd=Path(__file__).resolve().parents[1], stdout=log, stderr=subprocess.STDOUT)
                try:
                    await self.wait(lambda: (self.root / 'TEST_READY').exists())
                    await asyncio.gather(
                        qq.emit('C2C_MESSAGE_CREATE', {'id': 'TEST_UNKNOWN_SOURCE', 'content': 'TEST_QQ',
                            'author': {'user_openid': both.NATIVE},
                            'timestamp': both.datetime.now(both.timezone.utc).isoformat()}),
                        discord.emit('MESSAGE_CREATE', both.message(id='TEST_UNKNOWN_SOURCE', guild_id=None,
                            channel_id=both.NATIVE, author={**both.USER, 'id': both.NATIVE}, content='TEST_DISCORD')))
                    await asyncio.wait_for(asyncio.gather(qq.accepted.wait(), discord.accepted.wait()), 20)
                    self.assertEqual(len(qq.received), 1, qq.response_text)
                    before = self.rows('SELECT delivery_id,account_key,status FROM deliveries ORDER BY account_key')
                    self.assertEqual({row['account_key'] for row in before}, {a.key for a in both.ACCOUNTS.values()})
                    self.assertEqual({row['status'] for row in before}, {'sending'})
                    self.assertEqual(len(self.rows('SELECT * FROM delivery_attempts')), 2)
                    self.assertEqual(self.rows('SELECT * FROM delivery_receipts'), [])
                    process.kill()
                    self.assertEqual(await asyncio.wait_for(process.wait(), 10), -signal.SIGKILL)
                finally:
                    if process.returncode is None:
                        process.kill()
                        await process.wait()
                    release.set()
                await self.wait(lambda: not qq.connections and not discord.connections)
                async with both.application(config, both.reply):
                    await self.wait(lambda: len(self.rows("SELECT * FROM deliveries WHERE status='ambiguous'")) == 2)
                    await asyncio.sleep(1.5)  # Observe multiple sender polling intervals after recovery.
                    after = self.rows('SELECT delivery_id,account_key,status FROM deliveries ORDER BY account_key')
                    self.assertEqual(after, [{**row, 'status': 'ambiguous'} for row in before])
                    self.assertEqual(len(self.rows('SELECT * FROM delivery_attempts')), 2)
                    self.assertEqual(self.rows('SELECT * FROM delivery_receipts'), [])
                    self.assertEqual(len(qq.received), 1)
                    self.assertEqual(len([r for r in discord.requests if r['method'] == 'POST']), 1)


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--worker':
        asyncio.run(worker(sys.argv[2]))
    else:
        unittest.main()
