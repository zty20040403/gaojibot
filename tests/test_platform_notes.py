"""QQ notes are explicit on each model entry point; shared prompts stay neutral."""
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from src.plugins.ai_chat.application import background_delivery
from src.plugins.ai_chat.adapters.qq_official.notes import NOTES
from src.plugins.ai_chat.prompt import system_prompt
from tests.test_qq_official_runtime_sender import verified_ready_platform
from tests.test_qq_official_turn_endtoend import OfficialTurnFixture, model_response


FIXTURES = Path(__file__).parent / 'fixtures' / 'qq_official'


class PlatformNotesTests(unittest.TestCase):
    def test_qq_notes_snapshot(self):
        self.assertEqual(NOTES.encode(), (FIXTURES / 'platform_notes.txt').read_bytes())
        self.assertEqual(system_prompt(notes=NOTES).encode(), (FIXTURES / 'system_prompt.txt').read_bytes())

    def test_shared_prompt_does_not_inherit_qq_notes(self):
        text = system_prompt()
        for line in NOTES.splitlines():
            if line:
                self.assertNotIn(line, text)
        for phrase in ('QQ', '2 分钟', 'recall_message', '上限 10 MB', '上限 200 MB', '主动发言权限'):
            self.assertNotIn(phrase, text)


class ForegroundNotesTests(OfficialTurnFixture, unittest.IsolatedAsyncioTestCase):
    async def test_foreground_full_prompt_snapshot(self):
        requests = []

        async def completion(**kwargs):
            requests.append(kwargs)
            return model_response('TEST answer', [], kwargs)

        with patch('src.plugins.ai_chat.agent_loop._create_completion', new=completion):
            async with verified_ready_platform() as fake:
                app = self.application()
                app.settings = replace(app.settings, system_prompt='', style_examples='')
                runtime = await self.open_runtime(fake, app)
                await self.emit(fake, native='TEST_NOTES', content='TEST question')
                await self.complete('TEST_NOTES')
                await runtime.stop()
        self.assertTrue(requests)
        for request in requests:
            self.assertEqual([m for m in request['messages'] if m['role'] == 'system'],
                [{'role': 'system', 'content': (FIXTURES / 'system_prompt.txt').read_text()}])


class BackgroundNotesTests(unittest.IsolatedAsyncioTestCase):
    async def test_background_question_full_prompt_snapshot(self):
        from tests.test_platform_types import inbound

        source = inbound()
        profile = SimpleNamespace()
        app = SimpleNamespace(settings=SimpleNamespace(system_prompt='', style_examples=''),
            model_catalog=SimpleNamespace(resolve_preference=lambda _: profile))
        service = SimpleNamespace(app=app, runtime=SimpleNamespace(), notes=NOTES,
            calls=AsyncMock(return_value=source), restore=Mock(), record_usage=AsyncMock())
        registry = SimpleNamespace(definitions=lambda _: [], execute=AsyncMock())
        row = {'job_id': 'TEST_JOB', 'profile': 'TEST_PROFILE'}
        with patch.object(background_delivery, 'neutral_registry_for', return_value=registry), \
                patch.object(background_delivery, 'turn_window', return_value=((), '', '')), \
                patch.object(background_delivery, 'scoped', return_value=nullcontext()), \
                patch.object(background_delivery, '_enqueue', new=AsyncMock()), \
                patch.object(background_delivery, 'ask_deepseek_with_tools', new=AsyncMock(return_value='TEST answer')) as llm:
            async def calls(fn, *args, **kwargs):
                return fn(*args, **kwargs)
            service.restore = lambda _: source
            service.calls = calls
            await background_delivery._present(service, row, question='TEST question')
        self.assertEqual(llm.await_args.kwargs['system_prompt'].encode(),
            (FIXTURES / 'system_prompt.txt').read_bytes())
