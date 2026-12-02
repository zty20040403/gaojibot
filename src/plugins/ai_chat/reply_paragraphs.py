"""Pure reply boundaries, with caller-provided atomic/code ranges.

Blank lines and [split] end ordinary paragraphs. Fenced blocks are separate
paragraphs; their contents and structured/semantic atoms are never inspected as
control syntax. Returned offsets retain the caller's identity-bearing spans.
This only plans text: it grants no mention, quote or transport authority.
"""
from __future__ import annotations

from bisect import bisect_right
import re

_HEADING = re.compile(r"(?m)^ {0,3}#{1,6}[ \t]+\S")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_SEPARATOR = re.compile(r"\[split\]|\r?\n[^\S\r\n]*\r?\n|\r[^\S\r\n]*\r")


def paragraph_spans(source: str, *, protected=(), blocks=()) -> tuple[tuple[int, int], ...]:
    """Return nonempty spans, trimming only non-atomic surrounding whitespace.

    The renderer supplies sorted, disjoint ranges from its existing tokenizer;
    this helper never interprets model text as an identity or platform tag.
    """
    protected = tuple(protected)
    ends = tuple(end for _, end in protected)
    result = []

    def overlaps(start, end):
        index = bisect_right(ends, start)
        return index < len(protected) and protected[index][0] < end

    def add(start, end):
        while start < end and source[start].isspace() and not overlaps(start, start + 1):
            start += 1
        while end > start and source[end - 1].isspace() and not overlaps(end - 1, end):
            end -= 1
        if start < end:
            result.append((start, end))

    def ordinary(start, end):
        for match in _SEPARATOR.finditer(source, start, end):
            if overlaps(match.start(), match.end()):
                continue
            add(start, match.start())
            start = match.end()
        add(start, end)

    position = 0
    for start, end in blocks:
        ordinary(position, start)
        add(start, end)
        position = end
    ordinary(position, len(source))
    return tuple(result)


def code_ranges(text):
    start, marker, position = None, "", 0
    ranges = []
    for line in text.splitlines(keepends=True):
        match = _FENCE.match(line.rstrip("\r\n"))
        if match:
            run, rest = match.groups()
            if start is None:
                start, marker = position, run
            elif run[0] == marker[0] and len(run) >= len(marker) and not rest.strip():
                ranges.append((start, position + len(line)))
                start = None
        position += len(line)
    if start is not None:
        ranges.append((start, len(text)))
    return ranges


def section_spans(text, *, protected=(), blocks=(), max_chars=None):
    blocked = (*protected, *blocks)
    headings = [m.start() for m in _HEADING.finditer(text)
                if not any(start <= m.start() < end for start, end in blocked)]
    intro_end = headings[0] if headings else len(text)
    spans = list(paragraph_spans(text[:intro_end], protected=protected,
                                blocks=[pair for pair in blocks if pair[0] < intro_end]))
    for start, end in zip(headings, [*headings[1:], len(text)]):
        if max_chars is not None and end - start > max_chars:
            spans.extend((start + a, start + b) for a, b in paragraph_spans(
                text[start:end],
                protected=[(a-start, b-start) for a, b in protected if start <= a < end],
                blocks=[(a-start, b-start) for a, b in blocks if start <= a < end]))
        else:
            spans.append((start, end))
    result = []
    for start, end in spans:
        while start < end and text[start].isspace():
            start += 1
        while end > start and text[end-1].isspace():
            end -= 1
        if start < end and text[start:end] != "---":
            result.append((start, end))
    return result


def ready_section_prefix(text):
    # Hold the last section until another heading arrives. Introductory text
    # can go out at a blank line. Never treat code/math as a heading.
    if re.match(r"^\s*\[(?:silence|沉默)(?:[:：][^\]]+)?\]", text):
        return "", text
    blocks = code_ranges(text)
    protected = [(m.start(), m.end()) for m in re.finditer(
        r"`[^`]+`|\$\$[\s\S]*?\$\$|\\\[[\s\S]*?\\\]", text)]
    spans = section_spans(text, protected=protected, blocks=blocks)
    if len(spans) < 2:
        return "", text
    boundary = spans[-1][0]
    return text[:boundary], text[boundary:]


class ReplyStream:
    ready_prefix = staticmethod(ready_section_prefix)

    def __init__(self, platform):
        self.platform = platform
        self.index = 0

    async def __call__(self, text):
        await self.platform.send_fragment(text, self.index)
        self.index += 1
