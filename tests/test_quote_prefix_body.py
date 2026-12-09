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
        ("[#3 群友: 示例 (ID: sender)]21:07: 21:08 集合", "21:08 集合"),
        ("[#3 群友: 示例 (ID: sender)]21:07:\n集合", "集合"),
    ],
)
def test_quote_prefix_preserves_body(text, body):
    assert parse_prefix_marker(text) == (3, body)
    assert strip_prefix_marker(text) == body


@pytest.mark.parametrize("use_relative_time", [False, True])
def test_copied_rendered_header_is_removed(use_relative_time):
    body = "21:07: 集合"
    rendered = format_message_to_text(
        {
            "role": "user",
            "content": body,
            "sender_name": "示例",
            "sender_id": "sender",
            "timestamp": 1.0,
            "chat_id": "test:GroupMessage:sample",
            "quote_no": 3,
        },
        use_relative_time=use_relative_time,
    )

    assert parse_prefix_marker(rendered) == (3, body)
