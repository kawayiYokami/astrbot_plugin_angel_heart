from __future__ import annotations

from astrbot_plugin_angel_heart.roles.front_desk import FrontDesk


def _front_desk() -> FrontDesk:
    return object.__new__(FrontDesk)


def test_astrbot_history_fallback_limits_to_latest_seven_text_messages():
    front_desk = _front_desk()
    history = [{"role": "user", "content": f"消息{i}"} for i in range(10)]

    messages = front_desk._convert_astrbot_history_to_angelheart_format(history, 19)

    assert len(messages) == 7
    assert [msg["content"] for msg in messages] == [f"消息{i}" for i in range(3, 10)]


def test_astrbot_history_fallback_drops_tool_calls_and_tool_results():
    front_desk = _front_desk()
    history = [
        {"role": "user", "content": "保留1"},
        {
            "role": "assistant",
            "content": [{"type": "think", "think": "先想"}],
            "tool_calls": [{"id": "1", "type": "function", "function": {"name": "search", "arguments": "{}"}}],
        },
        {"role": "tool", "content": "工具结果", "tool_call_id": "1"},
        {
            "role": "assistant",
            "content": [{"type": "text", "text": "工具前的文本"}],
            "tool_calls": [{"id": "2", "type": "function", "function": {"name": "search", "arguments": "{}"}}],
        },
        {"role": "tool", "content": "工具结果2", "tool_call_id": "2"},
        {"role": "assistant", "content": [{"type": "text", "text": "保留2"}]},
    ]

    messages = front_desk._convert_astrbot_history_to_angelheart_format(history, 19)

    assert [msg["role"] for msg in messages] == ["user", "assistant", "assistant"]
    assert messages[0]["content"] == "保留1"
    # 带 tool_calls 的 assistant 只留自己的可见文本，think-only 的直接跳过
    assert messages[1]["content"] == [{"type": "text", "text": "工具前的文本"}]
    assert messages[2]["content"] == [{"type": "text", "text": "保留2"}]
    assert all("tool_calls" not in msg for msg in messages)
    assert all(msg["role"] != "tool" for msg in messages)


def test_astrbot_history_fallback_extracts_openai_content_parts():
    front_desk = _front_desk()
    history = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "正文"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}},
                {"type": "text", "text": "补充"},
            ],
        },
        {"role": "assistant", "content": None, "tool_calls": [{"id": "1"}]},
        {"role": "tool", "content": "工具结果", "tool_call_id": "1"},
    ]

    messages = front_desk._convert_astrbot_history_to_angelheart_format(history, 19)

    assert len(messages) == 1
    assert messages[0]["role"] == "user"
    assert messages[0]["content"] == "正文 补充"


def test_astrbot_history_fallback_stops_at_10k_text_tokens():
    front_desk = _front_desk()
    huge_text = "a" * 40000
    history = [
        {"role": "user", "content": "短消息"},
        {"role": "assistant", "content": huge_text},
        {"role": "user", "content": "最新消息"},
    ]

    messages = front_desk._convert_astrbot_history_to_angelheart_format(history, 19)

    assert [msg["content"] for msg in messages] == ["最新消息"]
