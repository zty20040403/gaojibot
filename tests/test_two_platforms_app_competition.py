"""Two OS processes start the same two-account application on local fakes."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from src.plugins.ai_chat.platform_delivery.store import AccountEndpointStore
from tests import test_two_platforms_runtime as both
from tests.fake_discord import FakeDiscord
from tests.fake_platform import FakePlatform
from tests.postgres_fixture import isolated_postgres_for_test


async def worker(config_path):
    config = json.loads(Path(config_path).read_text())
    root = Path(config['root'])
    try:
        while not (root.parent / 'TEST_START').exists():
            await asyncio.sleep(.02)
        async with both.application(config, both.reply) as host:
            tokens = {platform: host.context.accounts[account.key].adapter._token
                      for platform, account in both.ACCOUNTS.items()}
            (root / 'TEST_RESULT').write_text(json.dumps({'result': 'ready', 'pid': os.getpid(),
                'leases': {name: {'epoch': token.epoch, 'backend_pid': token.backend_pid}
                           for name, token in tokens.items()}}))
            while not (root.parent / 'TEST_RELEASE').exists():
                await asyncio.sleep(.02)
    except Exception as error:
        (root / 'TEST_RESULT').write_text(json.dumps({'result': 'failed', 'pid': os.getpid(),
                                                       'error': str(error)}))


class ApplicationCompetitionTests(unittest.IsolatedAsyncioTestCase):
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

    async def wait(self, predicate, timeout=40):
        async with asyncio.timeout(timeout):
            while not predicate():
                await asyncio.sleep(.03)

    async def test_two_application_processes_compete_for_the_same_pair(self):
        store = AccountEndpointStore(self.database)
        try:
            for account in both.ACCOUNTS.values():
                store.ensure_account(account)
        finally:
            store.close()
        async with FakePlatform() as qq, FakeDiscord() as discord:
            roots = [self.root / 'TEST_FIRST', self.root / 'TEST_SECOND']
            configs = []
            for root in roots:
                root.mkdir()
                configs.append(both.configuration(root, self.database, qq, discord))
            while configs[1]['port'] == configs[0]['port']:
                configs[1]['port'] = both.free_port()
            processes, logs = [], []
            try:
                for root, config in zip(roots, configs):
                    path = both.private(root / 'TEST_CONFIG', json.dumps(config))
                    log = (root / 'TEST_CHILD_LOG').open('w')
                    logs.append(log)
                    processes.append(await asyncio.create_subprocess_exec(sys.executable, '-m',
                        'tests.test_two_platforms_app_competition', '--worker', path,
                        env={k: v for k, v in os.environ.items() if k not in {'AI_POSTGRES_DSN', 'AI_POSTGRES_SCHEMA'}},
                        cwd=Path(__file__).resolve().parents[1], stdout=log, stderr=subprocess.STDOUT))
                (self.root / 'TEST_START').touch()
                await self.wait(lambda: all((root / 'TEST_RESULT').exists() for root in roots))
                results = [json.loads((root / 'TEST_RESULT').read_text()) for root in roots]
                self.assertEqual({r['pid'] for r in results}, {p.pid for p in processes})
                ready, = [r for r in results if r['result'] == 'ready']
                rejected, = [r for r in results if r['result'] == 'failed']
                self.assertEqual(rejected['error'], 'Discord account already leased')
                self.assertEqual(set(ready['leases']), set(both.ACCOUNTS))
                self.assertEqual(len({token['backend_pid'] for token in ready['leases'].values()}), 2)
                for platform, account in both.ACCOUNTS.items():
                    row, = self.rows('SELECT fencing_epoch,lock_backend_pid FROM qq_official_accounts WHERE account_key=?',
                                     (account.key,))
                    self.assertEqual(row, {'fencing_epoch': ready['leases'][platform]['epoch'],
                                           'lock_backend_pid': ready['leases'][platform]['backend_pid']})
                await asyncio.gather(
                    qq.emit('C2C_MESSAGE_CREATE', {'id': 'TEST_COMPETITION', 'content': 'TEST_QQ',
                        'author': {'user_openid': both.NATIVE}, 'timestamp': both.datetime.now(both.timezone.utc).isoformat()}),
                    discord.emit('MESSAGE_CREATE', both.message(id='TEST_COMPETITION', guild_id=None,
                        channel_id=both.NATIVE, author={**both.USER, 'id': both.NATIVE}, content='TEST_DISCORD')))
                await self.wait(lambda: len(self.rows("SELECT * FROM deliveries WHERE status='committed'")) == 2)
                self.assertEqual([r['payload']['markdown']['content'] for r in qq.received], ['TEST_REPLY_qq-official'])
                posts = [r for r in discord.requests if r['method'] == 'POST']
                self.assertEqual([(r['path'], r['payload']['content']) for r in posts],
                                 [(f'/channels/{both.NATIVE}/messages', 'TEST_REPLY_discord')])
            finally:
                (self.root / 'TEST_RELEASE').touch()
                for process in processes:
                    try:
                        await asyncio.wait_for(process.wait(), 20)
                    except TimeoutError:
                        process.kill()
                        await process.wait()
                for log in logs:
                    log.close()
            self.assertEqual([p.returncode for p in processes], [0, 0])


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--worker':
        asyncio.run(worker(sys.argv[2]))
    else:
        unittest.main()
