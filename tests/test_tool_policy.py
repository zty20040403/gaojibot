from __future__ import annotations

import unittest
from unittest.mock import AsyncMock



from src.plugins.ai_chat.tool_policy import (
    ToolCatalog,
    admin_tool_manifest,
    policy_for_tool,
    configure_tool_overrides,
    enabled_tool_definitions,
    set_tool_enabled,
    tool_enabled,
)
from src.plugins.ai_chat.tools import _base_registry
from src.plugins.ai_chat.tools.registry import FunctionTool, ToolRegistry
from tests.tool_loop_fixture import tool


class ToolPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        configure_tool_overrides({})
        self.addCleanup(configure_tool_overrides, {})
        self.catalog = ToolCatalog(
            [
                {
                    "type": "function",
                    "function": {
                        "name": "search",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "query": {
                                    "type": "string",
                                    "minLength": 1,
                                    "maxLength": 20,
                                },
                                "message_handle": {
                                    "type": "string",
                                    "pattern": r"^msg#[1-9][0-9]*$",
                                },
                                "limit": {
                                    "type": "integer",
                                    "minimum": 1,
                                    "maximum": 5,
                                },
                            },
                            "required": ["query"],
                            "additionalProperties": False,
                        },
                    },
                }
            ]
        )

    def test_accepts_declared_arguments(self) -> None:
        result = self.catalog.validate("search", {"query": "docs", "limit": 3})
        self.assertTrue(result.ok)

    def test_rejects_unknown_tool_missing_required_and_extra_fields(self) -> None:
        self.assertFalse(self.catalog.validate("shell", {}).ok)
        missing = self.catalog.validate("search", {"limit": 3})
        extra = self.catalog.validate("search", {"query": "docs", "group_id": 9})
        self.assertIn("必填", missing.message)
        self.assertIn("未声明字段", extra.message)

    def test_rejects_wrong_types_and_bounds(self) -> None:
        wrong_type = self.catalog.validate("search", {"query": "docs", "limit": True})
        too_large = self.catalog.validate("search", {"query": "docs", "limit": 9})
        self.assertIn("类型", wrong_type.message)
        self.assertIn("不能大于", too_large.message)

    def test_parse_errors_fail_before_schema(self) -> None:
        result = self.catalog.validate(
            "search",
            {},
            parse_error="invalid json",
        )
        self.assertFalse(result.ok)
        self.assertEqual(result.message, "invalid json")

    def test_rejects_malformed_canonical_handle(self) -> None:
        result = self.catalog.validate(
            "search",
            {"query": "docs", "message_handle": "123456"},
        )
        self.assertFalse(result.ok)
        self.assertIn("格式", result.message)

    def test_history_and_schedules_have_admin_policies_and_can_be_disabled(self) -> None:
        manifest = {item["name"]: item for item in admin_tool_manifest()}
        for name in ("history", "schedule_list", "schedule_set", "schedule_cancel"):
            with self.subTest(name=name):
                self.assertIn(name, manifest)
                self.assertNotIn("approval", manifest[name])
                set_tool_enabled(name, False)
                self.assertFalse(tool_enabled(name))
                self.assertEqual(enabled_tool_definitions([tool(name)]), [])
                set_tool_enabled(name, True)
                self.assertTrue(tool_enabled(name))
        self.assertEqual(policy_for_tool("history"), policy_for_tool("web_fetch"))
        self.assertEqual(policy_for_tool("schedule_list"), policy_for_tool("web_fetch"))
        self.assertEqual(policy_for_tool("schedule_set").idempotency, "non-idempotent")
        self.assertEqual(policy_for_tool("schedule_cancel").idempotency, "idempotent")

    def test_registry_rejects_tool_without_policy_at_construction(self) -> None:
        handler = FunctionTool(tool("TEST_MISSING_POLICY"), lambda _: True, AsyncMock())
        with self.assertRaisesRegex(ValueError, "TEST_MISSING_POLICY"):
            ToolRegistry([handler])

    def test_registered_tools_including_qq_media_have_policies(self) -> None:
        from src.plugins.ai_chat.adapters.qq_official.media_tools import NAMES
        for name in {*NAMES, *(handler.definition["function"]["name"] for handler in _base_registry().handlers)}:
            with self.subTest(name=name):
                self.assertIsNotNone(policy_for_tool(name))

    def test_disabled_tool_is_removed_from_model_catalog(self) -> None:
        definitions = [
            {
                "type": "function",
                "function": {"name": "web_search", "parameters": {"type": "object"}},
            },
            {
                "type": "function",
                "function": {"name": "context_search", "parameters": {"type": "object"}},
            },
        ]
        set_tool_enabled("web_search", False)

        enabled = enabled_tool_definitions(definitions)

        self.assertEqual(
            [item["function"]["name"] for item in enabled],
            ["context_search"],
        )


if __name__ == "__main__":
    unittest.main()
