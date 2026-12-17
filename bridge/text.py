"""Turning Muse's answers into LINE text bubbles."""
from __future__ import annotations

import re

# LINE allows 5000 characters per text message; keep a margin.
BUBBLE_LIMIT = 4500


def u16len(s: str) -> int:
    """Length in UTF-16 code units (an emoji outside the BMP counts as 2)."""
    return len(s.encode("utf-16-le")) // 2


def _fit(s: str, limit: int) -> int:
    """Largest index i such that s[:i] fits in `limit` UTF-16 units."""
    units = 0
    for i, ch in enumerate(s):
        units += 2 if ord(ch) > 0xFFFF else 1
        if units > limit:
            return i
    return len(s)


_FENCE = re.compile(r"^[ \t]*```[^\n]*\n?", re.M)
_HEADING = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+(.*?)[ \t]*#*[ \t]*$", re.M)
_BULLET = re.compile(r"^([ \t]*)[-*+][ \t]+", re.M)
_RULE = re.compile(r"^[ \t]*([-*_])([ \t]*\1){2,}[ \t]*$", re.M)
_IMAGE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)[^)]*\)")
_LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]+)[^)]*\)")
_BOLD = re.compile(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1")
_ITALIC = re.compile(r"(?<![\w*])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![\w*])")
_CODE = re.compile(r"`([^`\n]+)`")
_STRIKE = re.compile(r"~~(?=\S)(.+?)(?<=\S)~~")


def plain_text(md: str) -> str:
    """LINE shows text as-is, so drop Markdown markup that would appear as stray symbols."""
    s = _FENCE.sub("", md)
    s = _RULE.sub("──────", s)
    s = _HEADING.sub(r"【\1】", s)
    s = _BULLET.sub(r"\1• ", s)
    s = _IMAGE.sub(r"\1 \2", s)
    s = _LINK.sub(lambda m: m[1] if m[1] == m[2] else f"{m[1]} ({m[2]})", s)
    s = _BOLD.sub(r"\2", s)
    s = _ITALIC.sub(r"\1", s)
    s = _STRIKE.sub(r"\1", s)
    s = _CODE.sub(r"\1", s)
    return re.sub(r"\n{3,}", "\n\n", s)


def split_bubbles(text: str, limit: int = BUBBLE_LIMIT) -> list[str]:
    text = plain_text(text or "").strip()
    if not text:
        return []
    out: list[str] = []
    while u16len(text) > limit:
        hard = _fit(text, limit)
        cut = text.rfind("\n\n", 0, hard)
        if cut < hard // 2:
            cut = text.rfind("\n", 0, hard)
        if cut < hard // 2:
            cut = hard
        out.append(text[:cut].rstrip())
        text = text[cut:].lstrip("\n")
    if text:
        out.append(text)
    return out
