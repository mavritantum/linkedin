"""Agent Markdown -> Telegram HTML, plus message splitting."""
from __future__ import annotations

import html
import re

LIMIT = 4000

_FENCE = re.compile(r"```[\w+-]*\n?(.*?)```", re.S)
_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)")
_BOLD = re.compile(r"\*\*(.+?)\*\*|__(.+?)__")
_ITALIC = re.compile(r"(?<![\w*])\*(?!\s)([^*\n]+?)(?<!\s)\*(?![\w*])")
_STRIKE = re.compile(r"~~(.+?)~~")
_HEADING = re.compile(r"^#{1,6}\s+(.+)$", re.M)
_BULLET = re.compile(r"^(\s*)[-*]\s+", re.M)
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}.*$", re.M)


def md_to_html(text: str) -> str:
    stash: list[str] = []

    def keep(fragment: str) -> str:
        stash.append(fragment)
        return f"\x00{len(stash) - 1}\x00"

    text = _FENCE.sub(lambda m: keep(f"<pre>{html.escape(m.group(1).rstrip())}</pre>"), text)
    text = _INLINE_CODE.sub(lambda m: keep(f"<code>{html.escape(m.group(1))}</code>"), text)
    text = _LINK.sub(
        lambda m: keep(f'<a href="{html.escape(m.group(2), quote=True)}">{html.escape(m.group(1))}</a>'), text
    )
    text = html.escape(text, quote=False)
    text = _TABLE_SEP.sub("", text)
    text = _HEADING.sub(lambda m: f"<b>{m.group(1)}</b>", text)
    text = _BULLET.sub(lambda m: f"{m.group(1)}• ", text)
    text = _BOLD.sub(lambda m: f"<b>{m.group(1) or m.group(2)}</b>", text)
    text = _ITALIC.sub(lambda m: f"<i>{m.group(1)}</i>", text)
    text = _STRIKE.sub(lambda m: f"<s>{m.group(1)}</s>", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return re.sub(r"\x00(\d+)\x00", lambda m: stash[int(m.group(1))], text).strip()


def split(text: str, limit: int = LIMIT) -> list[str]:
    """Split on paragraph/line boundaries; never inside a <pre> block if avoidable."""
    if len(text) <= limit:
        return [text]
    parts: list[str] = []
    current = ""
    for para in re.split(r"(\n\n)", text):
        if len(current) + len(para) <= limit:
            current += para
            continue
        if current.strip():
            parts.append(current.strip())
        current = ""
        while len(para) > limit:
            cut = para.rfind("\n", 0, limit)
            cut = cut if cut > limit // 2 else limit
            parts.append(para[:cut].strip())
            para = para[cut:]
        current = para
    if current.strip():
        parts.append(current.strip())
    return [_balance(p) for p in parts]


def _balance(chunk: str) -> str:
    """Close tags left open by a split so Telegram accepts the HTML."""
    stack: list[str] = []
    out: list[str] = []
    pos = 0
    for m in re.finditer(r"<(/?)(b|i|s|code|pre|a)\b[^>]*>", chunk):
        out.append(chunk[pos : m.start()])
        pos = m.end()
        closing, tag = m.group(1), m.group(2)
        if closing:
            if tag in stack:
                stack.remove(tag)
                out.append(m.group(0))
            # an orphan closing tag (its opener went to the previous chunk) is dropped
        else:
            stack.append(tag)
            out.append(m.group(0))
    out.append(chunk[pos:])
    out.extend(f"</{tag}>" for tag in reversed(stack))
    return "".join(out)


def clip(text: str, n: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1] + "…"
