"""Shared delivery storage must not depend on the QQ adapter."""
from __future__ import annotations

import ast
import importlib.util
from pathlib import Path
import unittest


class DeliveryBoundaryTests(unittest.TestCase):
    def test_shared_package_does_not_import_qq_adapter(self):
        root = Path(__file__).resolve().parents[1]
        package = root / 'src' / 'plugins' / 'ai_chat' / 'platform_delivery'
        files = [*sorted(package.rglob('*.py')), package.parent / 'delivery.py']
        self.assertTrue(files)
        forbidden = 'src.plugins.ai_chat.adapters.qq_official'
        for path in files:
            module = '.'.join(path.relative_to(root).with_suffix('').parts)
            parent = module.rsplit('.', 1)[0]
            for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
                names = []
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    base = importlib.util.resolve_name('.' * node.level + (node.module or ''), parent)
                    names = [base, *(base + '.' + alias.name for alias in node.names)]
                for name in names:
                    with self.subTest(path=str(path.relative_to(root)), line=node.lineno):
                        self.assertFalse(name == forbidden or name.startswith(forbidden + '.'), name)
