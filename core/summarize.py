"""WP-A9: Model-context-sized map-reduce summarizer preserving source IDs and URLs."""

from __future__ import annotations

from typing import Any, Callable, Iterable


def summarize_items(
    items: Iterable[dict[str, Any]],
    chat_fn: Callable[[str], str],
    *,
    ctx_len: int = 4096,
    reserve_tokens: int = 512,
    chars_per_token: int = 4,
) -> str:
    """Summarize items via map-reduce without exceeding ctx_len per call, keeping IDs/URLs."""
    item_list = list(items)
    if not item_list:
        return "No items to summarize."

    avail_tokens = max(64, int(ctx_len) - int(reserve_tokens))
    # Leave room for the map/reduce instruction prefix
    budget_chars = max(160, avail_tokens * int(chars_per_token) - 96)

    formatted: list[str] = []
    for it in item_list:
        cid = str(it.get("id") or it.get("url") or "item")
        txt = str(it.get("text") or it.get("summary") or "").replace("\n", " ").strip()
        line = f"[{cid}] {txt}"
        if len(line) > budget_chars:
            line = line[: budget_chars - 3] + "..."
        formatted.append(line)

    def _chunk_lines(lines: list[str]) -> list[str]:
        chunks: list[str] = []
        cur: list[str] = []
        cur_len = 0
        for ln in lines:
            add_len = len(ln) + (1 if cur else 0)
            if cur and cur_len + add_len > budget_chars:
                chunks.append("\n".join(cur))
                cur = [ln]
                cur_len = len(ln)
            else:
                cur.append(ln)
                cur_len += add_len
        if cur:
            chunks.append("\n".join(cur))
        return chunks

    summaries: list[str] = []
    for ch in _chunk_lines(formatted):
        prompt = "Summarize concisely, preserving exact [ID] citations:\n" + ch
        summaries.append(str(chat_fn(prompt)).strip())

    while len(summaries) > 1:
        next_level: list[str] = []
        for ch in _chunk_lines(summaries):
            prompt = "Combine these summaries concisely, preserving exact [ID] citations:\n" + ch
            next_level.append(str(chat_fn(prompt)).strip())
        if len(next_level) >= len(summaries):
            return "\n".join(next_level)
        summaries = next_level

    return summaries[0] if summaries else ""
