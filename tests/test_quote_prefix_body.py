"""Synthetic coverage for body text immediately after a quote marker."""

import pytest

from astrbot_plugin_angel_heart.core.quote_target import (
    parse_prefix_marker,
    strip_prefix_marker,
)
from astrbot_plugin_angel_heart.core.utils.xml_formatter import format_message_to_text


@pytest.mark.parametrize(
    ("text", "body"),
    [
        ("[#3] 21:07 集合", "21:07 集合"),
        ("[#3]21:07: 集合", "21:07: 集合"),
        ("【#3 示例】21:07: 集合", "21:07: 集合"),
        ("[#3 群友: 示例 (ID: sender)] 21:07: 集合", "21:07: 集合"),
        ("[#3 群友: 示例 (ID: sender)]21:0712", "21:0712"),
        ("[#3 群友: 示例 (ID: sender)]21:07: 21:08 集合", "21:07: 21:08 集合"),
    ],
)
def test_quote_prefix_preserves_body(text, body):
    assert parse_prefix_marker(text) == (3, body)
    assert strip_prefix_marker(text) == body


@pytest.mark.parametrize(
    ("text", "body"),
    [
        ("[#3] 21:07 集合", "21:07 集合"),
        ("[#3] 21:07: 集合", "21:07: 集合"),
        ("[#3] (2026-12-09 20:17): 集合", "(2026-12-09 20:17): 集合"),
        ("[#3] (5分钟前): 集合", "(5分钟前): 集合"),
        ("[#3 小白] 21:07 集合", "21:07 集合"),
        ("[#3 群友: 小白 (ID: 123456)]21:07 集合", "21:07 集合"),
        ("[#3 群友: 小白 (ID: 123456)]21:07: 集合", "21:07: 集合"),
        ("[#3 群友: 小白 (ID: 123456)] (2026-12-09 20:17): 集合", "(2026-12-09 20:17): 集合"),
        ("[#3 群友: 小白 (ID: 123456)] (5分钟前): 集合", "(5分钟前): 集合"),
        ("[#3 群友: 小白 (ID: 123456)]21:0712", "21:0712"),
        ("[#3 群友: 小白 (ID: 123456)]后面还有字", "后面还有字"),
    ],
)
def test_quote_prefix_never_touches_outside_brackets(text, body):
    """括号外一个字符都不许删：时间、冒号、相对时间、紧贴正文全部原样保留。"""
    number, rest = parse_prefix_marker(text)
    assert number == 3
    assert rest == body
    assert text.endswith(rest)


@pytest.mark.parametrize("use_relative_time", [False, True])
def test_rendered_header_removes_only_first_bracket(use_relative_time):
    """真实渲染出的抬头，剥离结果必须等于第一个 ``]`` 之后的原文。"""
    rendered = format_message_to_text(
        {
            "role": "user",
            "content": "21:07: 集合",
            "sender_name": "示例",
            "sender_id": "sender",
            "timestamp": 1.0,
            "chat_id": "test:GroupMessage:sample",
            "quote_no": 3,
        },
        use_relative_time=use_relative_time,
    )

    number, rest = parse_prefix_marker(rendered)
    assert number == 3
    assert rest == rendered[rendered.index("]") + 1 :].lstrip()
    assert rest.endswith("21:07: 集合")
