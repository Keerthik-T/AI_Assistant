"""WP-A2: Real HTMLParser-based content sanitizer and Unicode normalizer."""

from __future__ import annotations

from html.parser import HTMLParser
import re
from typing import Any
import unicodedata

_ALWAYS_DROP_TAGS = frozenset({"script", "style", "noscript", "template", "svg"})
_BLOCK_TAGS = frozenset(
    {"p", "div", "li", "tr", "blockquote", "section", "article", "main", "header", "footer", "nav", "br", "h1", "h2", "h3", "h4", "h5", "h6"}
)
_HEADING_TAGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}
_VOID_TAGS = frozenset({"br", "hr", "img", "input", "meta", "link", "area", "base", "col", "embed", "source", "track", "wbr"})

_DISPLAY_NONE_RE = re.compile(r"display\s*:\s*none\b", re.IGNORECASE)
_VISIBILITY_HIDDEN_RE = re.compile(r"visibility\s*:\s*hidden\b", re.IGNORECASE)
_OPACITY_ZERO_RE = re.compile(r"opacity\s*:\s*0(?:\.0+)?\s*(?:;|$)", re.IGNORECASE)
_TINY_FONT_RE = re.compile(r"font-size\s*:\s*(?:0|1|2)(?:\.0+)?\s*(?:px|pt|em|rem|%)?\s*(?:;|$)", re.IGNORECASE)
_OFFSCREEN_RE = re.compile(r"(?:left|top|text-indent)\s*:\s*-\d{3,}\s*px", re.IGNORECASE)
_COLOR_RE = re.compile(r"(?:^|;)\s*color\s*:\s*([^;]+)", re.IGNORECASE)
_BG_RE = re.compile(r"(?:^|;)\s*background(?:-color)?\s*:\s*([^;]+)", re.IGNORECASE)
_MULTI_NL_RE = re.compile(r"\n{3,}")
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")


def _norm_color(raw: str) -> str:
    c = (raw or "").strip().lower().replace(" ", "")
    if c in ("#fff", "#ffffff", "white", "rgb(255,255,255)"):
        return "#ffffff"
    if c in ("#000", "#000000", "black", "rgb(0,0,0)"):
        return "#000000"
    return c


def _is_hidden_style(style: str) -> bool:
    if not style:
        return False
    if (
        _DISPLAY_NONE_RE.search(style)
        or _VISIBILITY_HIDDEN_RE.search(style)
        or _OPACITY_ZERO_RE.search(style)
        or _TINY_FONT_RE.search(style)
        or _OFFSCREEN_RE.search(style)
    ):
        return True
    cm = _COLOR_RE.search(style)
    if cm:
        fg = _norm_color(cm.group(1))
        bm = _BG_RE.search(style)
        bg = _norm_color(bm.group(1)) if bm else "#ffffff"
        if fg and fg == bg:
            return True
    return False


def sanitize_text(text: str) -> str:
    """Apply NFKC normalization and strip Unicode format (Cf) and tag characters."""
    norm = unicodedata.normalize("NFKC", text or "")
    out_chars: list[str] = []
    for ch in norm:
        cp = ord(ch)
        if 0xE0000 <= cp <= 0xE007F:
            continue
        if unicodedata.category(ch) == "Cf":
            continue
        out_chars.append(ch)
    return "".join(out_chars)


class _SanitizingHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, bool]] = []
        self.in_title = False
        self.title_parts: list[str] = []
        self.out_parts: list[str] = []
        self.removed_hidden = 0

    def _currently_hidden(self) -> bool:
        return any(hidden for _, hidden in self.stack)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        hidden = False
        if t in _ALWAYS_DROP_TAGS:
            hidden = True
            if t == "template":
                self.removed_hidden += 1
        elif "hidden" in attr_map:
            hidden = True
            self.removed_hidden += 1
        elif attr_map.get("aria-hidden", "").strip().lower() == "true":
            hidden = True
            self.removed_hidden += 1
        elif _is_hidden_style(attr_map.get("style", "")):
            hidden = True
            self.removed_hidden += 1

        if t == "title" and not self._currently_hidden() and not hidden:
            self.in_title = True

        if not self._currently_hidden() and not hidden:
            if t in _HEADING_TAGS:
                self.out_parts.append(f"\n{'#' * _HEADING_TAGS[t]} ")
            elif t in _BLOCK_TAGS:
                self.out_parts.append("\n")

        if t not in _VOID_TAGS:
            self.stack.append((t, hidden))

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self.in_title = False
        if not self._currently_hidden() and t in _BLOCK_TAGS:
            self.out_parts.append("\n")
        for idx in range(len(self.stack) - 1, -1, -1):
            if self.stack[idx][0] == t:
                del self.stack[idx:]
                break

    def handle_data(self, data: str) -> None:
        if self._currently_hidden():
            return
        if self.in_title:
            self.title_parts.append(data)
            return
        self.out_parts.append(data)

    def handle_comment(self, data: str) -> None:
        self.removed_hidden += 1


def sanitize_html(raw_html: str) -> dict[str, Any]:
    """Parse HTML safely, drop hidden elements/comments, and normalize Unicode."""
    parser = _SanitizingHTMLParser()
    parser.feed(raw_html or "")
    parser.close()

    title = sanitize_text("".join(parser.title_parts)).strip()
    joined = sanitize_text("".join(parser.out_parts))
    lines = [_MULTI_SPACE_RE.sub(" ", line).strip() for line in joined.splitlines()]
    text = "\n".join(line for line in lines if line)
    text = _MULTI_NL_RE.sub("\n\n", text).strip()
    return {
        "title": title,
        "text": text,
        "sanitized": True,
        "removed_hidden": parser.removed_hidden,
    }
