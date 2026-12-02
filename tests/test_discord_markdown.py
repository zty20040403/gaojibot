import unittest
from dataclasses import FrozenInstanceError

from src.discord_api.markdown import MarkupToken, parse_markup, render_markdown, split_message


class SplitMessageTests(unittest.TestCase):
    def assert_within_limit(self, parts):
        self.assertTrue(parts)
        self.assertTrue(all(0 < len(part) <= 2000 for part in parts))

    def test_short_messages_are_unchanged(self):
        for text in ("", "TEST_message\n", "字" * 2000, "```python\nTEST_code\n```\n"):
            with self.subTest(text=text[:30]):
                self.assertEqual(split_message(text), [text])

    def test_ordinary_long_text_prefers_line_boundaries(self):
        lines = ["TEST_line " * 90 + "\n"] * 7
        text = "".join(lines)
        parts = split_message(text)
        self.assert_within_limit(parts)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(part.endswith("\n") for part in parts))
        self.assertEqual("".join(parts), text)

    def test_exact_newline_boundary(self):
        line = "x" * 1999 + "\n"
        self.assertEqual(split_message(line + "TEST_end"), [line, "TEST_end"])

    def test_long_line_and_whitespace_are_preserved(self):
        text = "TEST_long_line " * 500 + "  \n\n"
        parts = split_message(text)
        self.assert_within_limit(parts)
        self.assertEqual("".join(parts), text)

    def test_unicode_is_counted_as_python_characters(self):
        text = "😀字é" * 1700
        parts = split_message(text)
        self.assert_within_limit(parts)
        self.assertEqual(len(parts[0]), 2000)
        self.assertEqual("".join(parts), text)

    def test_code_blocks_reopen_with_language(self):
        for opening, closing in (("```python", "```"), ("~~~rust", "~~~"), ("````js", "````")):
            for code in ("TEST_code = 1\n" * 400, "字😀" * 2500 + "\n"):
                with self.subTest(opening=opening, long_line=not code.startswith("TEST_")):
                    parts = split_message(f"{opening}\n{code}{closing}")
                    self.assert_within_limit(parts)
                    self.assertGreater(len(parts), 1)
                    bodies = []
                    for part in parts:
                        self.assertTrue(part.startswith(opening + "\n"))
                        self.assertTrue(part.endswith("\n" + closing))
                        self.assertTrue(part[len(opening) + 1:-len(closing)].strip())
                        bodies.append(part[len(opening) + 1:-len(closing)].replace("\n", ""))
                    self.assertEqual("".join(bodies), code.replace("\n", ""))

    def test_prose_and_code_share_messages(self):
        code = "TEST_code(); // 注释\n" * 200
        text = "字" * 1500 + "\n```rust\n" + code + "```\nTEST_after"
        parts = split_message(text)
        self.assert_within_limit(parts)
        for part in parts:
            self.assertEqual(sum(line.startswith("```") for line in part.splitlines()) % 2, 0)
        self.assertTrue(parts[-1].endswith("```\nTEST_after"))
        def without_fences(value):
            return value.replace("```rust\n", "").replace("```", "").replace("\n", "")

        self.assertEqual(without_fences("".join(parts)), without_fences(text))

    def test_fence_headers_too_large_to_repeat_are_hard_cut(self):
        for text in ("`" * 4001, "```" + "TEST_language" * 200 + "\nTEST_code\n```"):
            with self.subTest(text=text[:30]):
                parts = split_message(text)
                self.assert_within_limit(parts)
                self.assertEqual("".join(parts), text)

    def test_opening_fence_moves_to_next_message_when_needed(self):
        prose = "x" * 1988 + "\n"
        code = "```python\nTEST_code\n```"
        self.assertEqual(split_message(prose + code), [prose, code])

    def test_other_fence_and_shorter_run_do_not_close_block(self):
        opening = "````python"
        code = "TEST_code\n~~~\n```\n" + "TEST_line\n" * 400
        parts = split_message(f"{opening}\n{code}`````")
        self.assert_within_limit(parts)
        self.assertTrue(all(part.startswith(opening + "\n") for part in parts))
        self.assertTrue(parts[-1].endswith("`````"))


class RenderMarkdownTests(unittest.TestCase):
    def test_table_is_fenced_and_deep_heading_is_shallow(self):
        text = "#### TEST_compare\n  | TEST_name | TEST_value |  \n|:---|---:|\n| TEST_a | TEST_b |\n\nTEST_end\n"
        expected = "### TEST_compare\n```\n| TEST_name | TEST_value |\n|:---|---:|\n| TEST_a | TEST_b |\n```\n\nTEST_end\n"
        self.assertEqual(render_markdown(text), expected)

    def test_existing_fences_remain_unchanged(self):
        table = "#### TEST_heading\n| TEST_name |\n|---|\n| TEST_value |"
        for opening, closing in (("```md", "```"), ("~~~md", "~~~~"), ("````md", "````")):
            with self.subTest(opening=opening):
                text = f"{opening}\n{table}\n{closing}"
                self.assertEqual(render_markdown(text), text)

    def test_only_actual_pipe_tables_are_fenced(self):
        for text in ("| TEST_single |", "| TEST_header |\n| TEST_not_rule |", "| TEST_header |\n---", "| TEST_header |\n|:|", "", "TEST_plain\n"):
            with self.subTest(text=text):
                self.assertEqual(render_markdown(text), text)

    def test_table_after_fence_is_rendered(self):
        self.assertEqual(
            render_markdown("~~~\nTEST_code\n~~~\n| TEST_header |\n|---|"),
            "~~~\nTEST_code\n~~~\n```\n| TEST_header |\n|---|\n```",
        )

    def test_heading_levels(self):
        text = "# TEST_h1\n### TEST_h3\n##### TEST_h5\n###### TEST_h6\n####### TEST_h7\n####TEST_not_heading"
        self.assertEqual(
            render_markdown(text),
            "# TEST_h1\n### TEST_h3\n### TEST_h5\n### TEST_h6\n####### TEST_h7\n####TEST_not_heading",
        )


class ParseMarkupTests(unittest.TestCase):
    def test_all_markup_kinds_preserve_original_text(self):
        text = "TEST_hi <@111><@!222> <@&333> <#444> <:TEST_smile:555> <a:TEST_wave:666> TEST_end"
        self.assertEqual(parse_markup(text), (
            MarkupToken("text", "TEST_hi "),
            MarkupToken("user", "<@111>", id="111"),
            MarkupToken("user", "<@!222>", id="222"),
            MarkupToken("text", " "),
            MarkupToken("role", "<@&333>", id="333"),
            MarkupToken("text", " "),
            MarkupToken("channel", "<#444>", id="444"),
            MarkupToken("text", " "),
            MarkupToken("emoji", "<:TEST_smile:555>", id="555", name="TEST_smile"),
            MarkupToken("text", " "),
            MarkupToken("emoji", "<a:TEST_wave:666>", id="666", name="TEST_wave", animated=True),
            MarkupToken("text", " TEST_end"),
        ))
        self.assertEqual("".join(token.text for token in parse_markup(text)), text)

    def test_unrecognized_text_is_preserved_as_one_token(self):
        text = "TEST_字😀 <@TEST_user> <@!> <@&TEST_role> <#TEST_channel> <:TEST_bad-name:111> <::222> <a:TEST_name:TEST_id> <@１２３> @everyone <TEST_unclosed"
        self.assertEqual(parse_markup(text), (MarkupToken("text", text),))

    def test_unknown_tags_around_recognized_tokens_are_preserved(self):
        text = "<TEST_outer<@111>>\n<TEST_unknown>"
        self.assertEqual(parse_markup(text), (
            MarkupToken("text", "<TEST_outer"),
            MarkupToken("user", "<@111>", id="111"),
            MarkupToken("text", ">\n<TEST_unknown>"),
        ))

    def test_empty_text_and_frozen_tokens(self):
        self.assertEqual(parse_markup(""), ())
        token = MarkupToken("text", "TEST_text")
        with self.assertRaises(FrozenInstanceError):
            token.text = "TEST_changed"


if __name__ == "__main__":
    unittest.main()
