"""The shared model turn and consumer do not select a concrete adapter."""
import ast
import importlib.util
from pathlib import Path
import unittest


class TurnConsumerBoundaryTests(unittest.TestCase):
    def test_model_loop_and_consumer_do_not_import_qq(self):
        root = Path(__file__).resolve().parents[1]
        for name in ('platform_chat', 'turn_consumer', 'turn_context'):
            path = root / 'src/plugins/ai_chat/application' / (name + '.py')
            module = 'src.plugins.ai_chat.application.' + name
            for node in ast.walk(ast.parse(path.read_text())):
                names = []
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    base = importlib.util.resolve_name('.' * node.level + (node.module or ''), module.rsplit('.', 1)[0])
                    names = [base, *(base + '.' + alias.name for alias in node.names)]
                for imported in names:
                    with self.subTest(module=module, line=node.lineno):
                        self.assertFalse(imported.startswith('src.plugins.ai_chat.adapters.'), imported)
