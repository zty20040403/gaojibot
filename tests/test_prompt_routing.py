"""Verify key routing and behavior rules in the built system prompt."""
from __future__ import annotations

import unittest

from src.plugins.ai_chat.prompt import system_prompt


class PromptRoutingTests(unittest.TestCase):
    def test_system_prompt_contains_required_routing_constraints(self) -> None:
        text = system_prompt()
        for phrase in (
            "假小子：短发、卫衣、说话大大咧咧",
            "要查好几样就写进同一个程序一起查，或者同一轮里一起调用多个工具",
            '有人问"刚才聊到哪了"，就用 history 总结最近一段',
            "很多步的活交给后台，同一次输出里先回一句接了、大概多久",
            "先用 say 说一声",
            "放进同一个 queries",
            "先 say 已知结论",
            "不猜同音字",
            "不要拿链接去 web_search",
            "只看了标题和简介",
            "send_sticker 只能发表情包库里的图",
            '不要说"听成""听错了"',
        ):
            self.assertIn(phrase, text)
        for removed in ("[常驻程序]", "frontend_processed", "请求预留", "供应商实际账单"):
            self.assertNotIn(removed, text)

    def test_memory_is_written_and_tidied_by_the_reader(self):
        text = system_prompt()
        memory = text.split("记忆：", 1)[1]
        for phrase in (
            "没人替你整理", "memory_append", "每条写清是谁的事", "别写“我”", "## 群里", "gaoji：……",
            "memory_write", "80%", "通读整份", "合并重复、删过期的", "（日期 #消息编号）",
            "/work/.gaoji/memory/<名字>.md", "用 shell 读", "旧聊天用 history 找原文，别写摘要",
            "要记就先记好再回话", "“你记了我啥”就按这份笔记答", "删掉那个人的条目", "`promise`", "`done`",
        ):
            self.assertIn(phrase, memory)
        for removed in ("impression", "印象卡", "[对说话人的印象]", "[本群过往看法]", "每晚会有人"):
            self.assertNotIn(removed, text)

    def test_tool_catalog_retains_memory_and_promises_without_impressions(self):
        from src.plugins.ai_chat.tool_policy import TOOL_POLICIES
        from src.plugins.ai_chat.tools import _base_registry

        names = {handler.definition['function']['name'] for handler in _base_registry().handlers}
        self.assertTrue({'memory_append', 'memory_write', 'promise'}.issubset(names))
        self.assertNotIn('impression', names)
        self.assertNotIn('impression', TOOL_POLICIES)


if __name__ == "__main__":
    unittest.main()
