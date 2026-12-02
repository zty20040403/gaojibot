"""Pure Discord message splitting, Markdown rendering and markup parsing."""

import re
from dataclasses import dataclass
from typing import Literal


LIMIT = 2000
_MARKUP = re.compile(
    r"<@!?(?P<user>[0-9]+)>|<@&(?P<role>[0-9]+)>|<#(?P<channel>[0-9]+)>"
    r"|<(?P<animated>a?):(?P<name>\w+):(?P<emoji>[0-9]+)>"
)


@dataclass(frozen=True)
class MarkupToken:
    kind: Literal["text", "user", "role", "channel", "emoji"]
    text: str
    id: str | None = None
    name: str | None = None
    animated: bool = False


def parse_markup(text: str) -> tuple[MarkupToken, ...]:
    """Recognize mentions and custom emoji without resolving their identities."""
    tokens = []
    end = 0
    for match in _MARKUP.finditer(text):
        if match.start() > end:
            tokens.append(MarkupToken("text", text[end:match.start()]))
        if match["user"] is not None:
            token = MarkupToken("user", match[0], id=match["user"])
        elif match["role"] is not None:
            token = MarkupToken("role", match[0], id=match["role"])
        elif match["channel"] is not None:
            token = MarkupToken("channel", match[0], id=match["channel"])
        else:
            token = MarkupToken(
                "emoji", match[0], id=match["emoji"], name=match["name"],
                animated=match["animated"] == "a",
            )
        tokens.append(token)
        end = match.end()
    if end < len(text):
        tokens.append(MarkupToken("text", text[end:]))
    return tuple(tokens)


def _opens(line: str) -> str | None:
    match = re.match(r"\s*(`{3,}|~{3,})", line)
    return match[1] if match else None


def _closes(run: str, line: str) -> bool:
    line = line.strip()
    return line.startswith(run) and all(char == run[0] for char in line)


def _is_rule(line: str) -> bool:
    cells = line.strip().strip("|").split("|")
    return all(cell.strip().strip(":") and set(cell.strip().strip(":")) == {"-"} for cell in cells)


def render_markdown(text: str) -> str:
    """Fence pipe tables and reduce level 4–6 headings to Discord's level 3."""
    lines = text.split("\n")
    out = []
    fence = None
    i = 0
    while i < len(lines):
        line = lines[i]
        if fence is not None:
            if _closes(fence, line):
                fence = None
        elif (opening := _opens(line)) is not None:
            fence = opening
        elif (
            line.lstrip().startswith("|")
            and i + 1 < len(lines)
            and lines[i + 1].lstrip().startswith("|")
            and _is_rule(lines[i + 1])
        ):
            out.append("```")
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                out.append(lines[i].strip())
                i += 1
            out.append("```")
            continue
        else:
            line = re.sub(r"^#{4,6} ", "### ", line)
        out.append(line)
        i += 1
    return "\n".join(out)


def _closed(part: str, fence: tuple[str, str] | None) -> str:
    if fence is None:
        return part
    return part + ("" if part.endswith("\n") else "\n") + fence[1]


def split_message(text: str) -> list[str]:
    """Split at line boundaries, closing and reopening any cut code blocks."""
    if len(text) <= LIMIT:
        return [text]
    parts = []
    part = prefix = ""
    fence = None
    for line in text.splitlines(keepends=True):
        after = fence
        if fence is not None:
            if _closes(fence[1], line):
                after = None
        elif (run := _opens(line)) is not None:
            # An oversized opener cannot be repeated within Discord's limit.
            if len(line.strip()) + len(run) + 2 < LIMIT:
                after = (line.strip(), run)

        if len(_closed(part + line, after)) > LIMIT and len(part) > len(prefix):
            parts.append(_closed(part, fence))
            part = prefix = fence[0] + "\n" if fence else ""
        while len(_closed(part + line, after)) > LIMIT:
            room = LIMIT - len(part) - (len(fence[1]) + 1 if fence else 0)
            part += line[:room]
            line = line[room:]
            parts.append(_closed(part, fence))
            part = prefix = fence[0] + "\n" if fence else ""
        if not part and fence is None and after is not None:
            prefix = line
        part += line
        fence = after
    if part:
        parts.append(part)
    return parts
