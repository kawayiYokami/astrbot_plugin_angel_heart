"""点名命中：非人文本清洗 + 带词边界的短语匹配（issue #103）。"""

from __future__ import annotations

from astrbot_plugin_angel_heart.core.utils.message_hits import (
    match_phrases,
    phrase_hit,
    strip_non_human_text,
)

# ---------------------------------------------------------------------------
# match_phrases：AI 不在英文单词 / base64 / URL 里误命中
# ---------------------------------------------------------------------------


def test_ai_not_hit_inside_english_words():
    for text in ("email 发你了", "wait 一下", "main", "detail"):
        assert match_phrases(text, ["AI"], casefold=True) == []


def test_ai_hit_in_normal_text():
    assert match_phrases("AI是什么", ["AI"], casefold=True) == ["AI"]
    assert match_phrases("AI，你看这个", ["AI"], casefold=True) == ["AI"]
    assert match_phrases("ai 在吗", ["AI"], casefold=True) == ["AI"]


def test_ai_not_hit_inside_short_base64_fragment():
    # 真实 fileid 片段：AI 前后都是 base64 字符，词边界即可挡住
    assert match_phrases("…BiYkAIg_woo…", ["AI"], casefold=True) == []


def test_ai_not_hit_inside_long_base64_run():
    # AI 两侧恰好是 + / 边界符，只有清洗掉整段 base64 才能挡住
    assert match_phrases("fileid=AAAA+AI/BBBBBBBBBBBBBBBB", ["AI"], casefold=True) == []


def test_ai_not_hit_inside_url():
    assert (
        match_phrases("看这个 https://example.com/?ai=1", ["AI"], casefold=True) == []
    )


def test_supplement_block_shape_produces_no_hit():
    text = "[消息自带内容补充]\n[图片]\n资源链接：https://example.com/pic"
    assert match_phrases(text, ["AI", "助手"], casefold=True) == []


def test_supplement_block_body_alias_produces_no_hit():
    # 块体里出现 AI，剥掉整块后不应命中
    text = "[消息自带内容补充]\n卡片标题 AI 推荐\n资源链接：https://example.com/pic"
    assert match_phrases(text, ["AI"], casefold=True) == []


def test_chinese_alias_hits_inside_phrase():
    # 中文边缘不查边界：为助手写 里仍然命中（已知限制，锁住行为）
    assert match_phrases("为助手写", ["助手"]) == ["助手"]


def test_mixed_alias_respects_leading_word_boundary():
    assert match_phrases("AI助手在吗", ["AI助手"], casefold=True) == ["AI助手"]
    assert match_phrases("xAI助手", ["AI助手"], casefold=True) == []


def test_normal_sentence_still_hits_alias():
    assert match_phrases("今天的 AI 好笨", ["AI"], casefold=True) == ["AI"]


# ---------------------------------------------------------------------------
# strip_non_human_text：逐类剥离规则
# ---------------------------------------------------------------------------


def test_strip_supplement_block_until_next_marker_or_end():
    text = "在吗 [消息自带内容补充]\n图片描述 AI\n资源链接：https://a.b/c"
    cleaned = strip_non_human_text(text)
    assert "在吗" in cleaned
    assert "消息自带内容补充" not in cleaned
    assert "图片描述" not in cleaned
    assert "https" not in cleaned


def test_strip_supplement_block_stops_at_next_known_marker():
    text = "你好 [消息自带内容补充]\n块体 [引用消息正文]\n引用内容"
    cleaned = strip_non_human_text(text)
    assert "块体" not in cleaned
    assert "引用内容" in cleaned


def test_strip_url():
    cleaned = strip_non_human_text("看这个 https://example.com/a?ai=1 吧")
    assert "https" not in cleaned
    assert "看这个" in cleaned and "吧" in cleaned


def test_strip_long_base64():
    raw = "AAAA+AI/BBBBBBBBBBBBBBBB"
    cleaned = strip_non_human_text(f"x {raw} y")
    assert raw not in cleaned
    assert "x" in cleaned and "y" in cleaned


def test_strip_short_base64_like_fragment_is_kept():
    # 不足 20 位不当作 base64（交给词边界处理）
    assert "BiYkAIg_woo" in strip_non_human_text("…BiYkAIg_woo…")


def test_strip_hash_codes():
    for length in (32, 40, 64):
        raw = "a1" * (length // 2)
        cleaned = strip_non_human_text(f"id {raw} end")
        assert raw not in cleaned
        assert "id" in cleaned and "end" in cleaned


def test_strip_bracket_placeholders():
    cleaned = strip_non_human_text("[图片][表情][文件][语音][视频][动画表情] 你好")
    for tag in ("图片", "表情", "文件", "语音", "视频", "动画表情"):
        assert tag not in cleaned
    assert "你好" in cleaned


def test_strip_long_symbol_run():
    raw = "+=======+"
    cleaned = strip_non_human_text(f"结果 {raw} 完")
    assert raw not in cleaned
    assert "结果" in cleaned and "完" in cleaned


def test_strip_empty_text():
    assert strip_non_human_text("") == ""


# ---------------------------------------------------------------------------
# phrase_hit：边界断言的直接行为
# ---------------------------------------------------------------------------


def test_phrase_hit_empty_phrase_is_false():
    assert phrase_hit("anything", "") is False
    assert phrase_hit("", "AI") is False


def test_phrase_hit_does_not_depend_on_backslash_b():
    # Python 3 的 \b 含中文，\bAI\b 在 AI是什么 上会失效
    assert phrase_hit("AI是什么", "AI") is True


def test_phrase_hit_casefold():
    assert phrase_hit("AI 在吗", "ai", casefold=True) is True
    assert phrase_hit("wait 一下", "AI", casefold=True) is False
