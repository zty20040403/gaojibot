"""QQ Markdown display fixes."""
import re

from ...reply_paragraphs import code_ranges


def normalize_markdown(text):
    blocks = code_ranges(text)
    result, position = [], 0
    for line in text.splitlines(keepends=True):
        in_code = any(a <= position < b for a, b in blocks)
        position += len(line)
        if in_code:
            result.append(line)
            continue
        if line.strip() == "---":
            continue
        line = re.sub(r"[ \t]+(?=\r?$|\r?\n)", "", line)
        # QQ swallows an ordinary space after bold; NBSP keeps it visible.
        line = re.sub(r"(\*\*[^*\n]+\*\*) +", lambda m: m[1] + "\u00a0", line)
        result.append(line)
    return "".join(result)
