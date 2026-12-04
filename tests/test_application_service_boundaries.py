"""Application services never import a concrete account adapter."""
import ast
import importlib.util
from pathlib import Path
import unittest


class ApplicationBoundaryTests(unittest.TestCase):
    def test_shared_services_and_tools_do_not_import_adapters(self):
        root = Path(__file__).resolve().parents[1]
        package = root / 'src/plugins/ai_chat/application'
        for path in sorted([*package.rglob('*.py'), *(package.parent / 'tools').rglob('*.py')]):
            module = '.'.join(path.relative_to(root).with_suffix('').parts)
            parent = module.rsplit('.', 1)[0]
            for node in ast.walk(ast.parse(path.read_text())):
                names = []
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    base = importlib.util.resolve_name('.' * node.level + (node.module or ''), parent)
                    names = [base, *(base + '.' + alias.name for alias in node.names)]
                for name in names:
                    with self.subTest(path=str(path.relative_to(root)), line=node.lineno):
                        self.assertFalse(name.startswith('src.plugins.ai_chat.adapters.'), name)
