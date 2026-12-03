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
    assert (
        match_phrases("fileid=AAAA+AI/BBBBBBBBBBBBBBBB7x", ["AI"], casefold=True) == []
    )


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
    raw = "AAAA+AI/BBBBBBBBBBBBBBBB7x"
    cleaned = strip_non_human_text(f"x {raw} y")
    assert raw not in cleaned
    assert "x" in cleaned and "y" in cleaned


def test_strip_short_base64_like_fragment_is_kept():
    # 不足 20 位不当作 base64（交给词边界处理）
    assert "BiYkAIg_woo" in strip_non_human_text("…BiYkAIg_woo…")


def test_strip_hash_codes():
    for length in (32, 40, 64):
        # 纯小写十六进制：git sha、md5、sha256，全小写也必须剥掉
        raw = ("a1b2c3d4e5f6a7b8" * 4)[:length]
        assert len(raw) == length and raw.islower()
        cleaned = strip_non_human_text(f"id {raw} end")
        assert raw not in cleaned
        assert "id" in cleaned and "end" in cleaned


def test_strip_git_sha_keeps_surrounding_text():
    # 40 位纯小写十六进制 commit sha（git 实际长度）
    sha = "f424b67f54643d07bf3f8f68d2a5b1b5a5d9cc6e"
    assert len(sha) == 40
    cleaned = strip_non_human_text(f"fix commit {sha} 里的问题")
    assert sha not in cleaned
    assert "里的问题" in cleaned


def test_non_hex_40_char_run_not_stripped_by_hex_rule():
    # 40 位字母数字但含十六进制外字符：十六进制判据不命中
    lowercase = "g" * 20 + "z" * 20
    assert len(lowercase) == 40
    # 全小写无数定大写/数字，base64 形态判据也不剥
    assert lowercase in strip_non_human_text(f"x {lowercase} y")
    # 混合大小写 + 数字的 40 位串仍归 base64 形态判据剥离
    mixed = ("gZ9" * 14)[:40]
    assert len(mixed) == 40 and mixed.isalnum()
    assert mixed not in strip_non_human_text(f"x {mixed} y")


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


# ---------------------------------------------------------------------------
# issue #103 回归：URL 吞中文 / 占位符吞称呼 / 长标识符 / 唤醒词端到端
# ---------------------------------------------------------------------------


def test_url_does_not_swallow_adjacent_chinese():
    # 链接后紧挨着中文：只剥链接，中文保留，点名仍命中
    assert match_phrases("看看https://a.cn/x助手说的", ["助手"]) == ["助手"]


def test_url_with_chinese_path_fully_stripped():
    # 中文在链接路径中间、末尾回到 ASCII：整段链接连同中文一起剥掉
    text = "看看这个 https://a.cn/x鲸鱼/1.jpg 拍的"
    cleaned = strip_non_human_text(text)
    assert "鲸鱼" not in cleaned
    assert match_phrases(text, ["鲸鱼"]) == []
    assert "拍的" in cleaned


def test_url_ending_with_chinese_path_fully_stripped():
    # 链接尾部是中文路径（前面紧跟 "/"）：属于 URL 本身，整段剥
    cleaned = strip_non_human_text("见 https://a.cn/中文路径")
    assert "中文" not in cleaned


def test_url_with_emoji_tail():
    # emoji 属于非 ASCII 尾巴，连同紧随的中文一起回退到正文，链接本身剥净
    cleaned = strip_non_human_text("看图https://a.cn/x.png😀好笑")
    assert "https" not in cleaned and "a.cn" not in cleaned
    assert "好笑" in cleaned


def test_human_bracket_alias_still_hits():
    assert match_phrases("[助手]在吗", ["助手"]) == ["助手"]


def test_human_bracket_alias_with_multi_char_name_hits():
    assert match_phrases("[阿米娅]在吗", ["阿米娅"]) == ["阿米娅"]


def test_whitelisted_placeholder_stripped_but_text_kept():
    assert "图片" not in strip_non_human_text("[图片]")
    cleaned = strip_non_human_text("[图片]在吗")
    assert "图片" not in cleaned
    assert "在吗" in cleaned


def test_long_snake_case_identifier_not_stripped():
    text = "astrbot_plugin_angel_heart 是什么"
    cleaned = strip_non_human_text(text)
    assert "astrbot_plugin_angel_heart" in cleaned
    assert "是什么" in cleaned
    # 旁挂一个真正的 focus 词仍能命中
    assert match_phrases(text + " 助手", ["助手"]) == ["助手"]


def test_long_lowercase_word_not_stripped():
    assert "internationalization" in strip_non_human_text("internationalization")


def test_detect_wake_word_end_to_end():
    from types import SimpleNamespace

    from astrbot_plugin_angel_heart.core.angel_heart_status import StatusChecker

    chat_config = SimpleNamespace(
        enter_on_mention_only=True,
        force_reply_when_summoned=False,
        alias="AI",
    )
    config_manager = SimpleNamespace(for_chat=lambda chat_id: chat_config)
    checker = StatusChecker(config_manager, SimpleNamespace())

    assert checker._detect_wake_word("email 发你了", "chat") is False
    assert checker._detect_wake_word("AI 你看", "chat") is True


def test_alias_survives_symbol_run_stripping():
    text = "++++++++ 助手 ++++++++"
    assert "助手" in strip_non_human_text(text)
    assert match_phrases(text, ["助手"]) == ["助手"]
