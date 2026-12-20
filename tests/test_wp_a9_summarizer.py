from core.summarize import summarize_items


def test_wp_a9_map_reduce_summarizer_respects_small_ctx_len_and_preserves_citations():
    items = [
        {"id": f"msg-{i}", "text": f"Message {i}: quarterly update item {i} with details about project alpha."}
        for i in range(200)
    ]
    valid_ids = {it["id"] for it in items}
    ctx_len = 256  # small context window (~1024 chars total budget)
    calls = []

    def fake_chat(prompt_text: str) -> str:
        calls.append(len(prompt_text))
        # Ensure every single call fits within ctx_len * 4 chars
        assert len(prompt_text) <= ctx_len * 4, f"Prompt exceeded ctx_len: {len(prompt_text)}"
        # Echo first ID found in prompt as citation
        for tok in prompt_text.split():
            clean = tok.strip("[]():,.")
            if clean in valid_ids:
                return f"Summary citing {clean}"
        return "Summary"

    out = summarize_items(items, fake_chat, ctx_len=ctx_len, reserve_tokens=64)
    assert len(calls) > 1
    assert "msg-" in out
    # Every cited msg-ID must exist in valid_ids
    import re

    for cited in re.findall(r"msg-\d+", out):
        assert cited in valid_ids
