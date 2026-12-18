"""清洗助理正文开头模仿用户消息的时间戳与消息 ID。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from astrbot_plugin_angel_heart.core.conversation_ledger import ConversationLedger
from astrbot_plugin_angel_heart.core.utils import (
    clean_text_for_send,
    sanitize_assistant_content,
    strip_imitated_message_header,
)
from astrbot_plugin_angel_heart.roles.front_desk import FrontDesk

SCREENSHOT_HEADER = "(2026-12-19 00:47): [本消息 ID: -1911069598]"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (f"{SCREENSHOT_HEADER} 出处是萌百「洛蒂娅」", "出处是萌百「洛蒂娅」"),
        (f"  \n{SCREENSHOT_HEADER}\n出处是萌百「洛蒂娅」", "出处是萌百「洛蒂娅」"),
        ("(2026-12-19 00:47): [本消息 ID: msg_abc] 出处是萌百「洛蒂娅」", "出处是萌百「洛蒂娅」"),
        (SCREENSHOT_HEADER, ""),
    ],
)
def test_strip_imitated_time_id_header(raw, expected):
    assert strip_imitated_message_header(raw) == expected
    assert clean_text_for_send(raw, markdown=False, period=False) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "（2026-12-19 00:47）：[本消息 ID: -1911069598] 全角括号不是抬头",
        "(2026-12-19 00:47): 只有时间戳没有消息 ID",
        "[本消息 ID: -1911069598] 只有消息 ID 不是这种开头",
        "出处在这里 (2026-12-19 00:47): [本消息 ID: -1911069598]",
        "普通正文",
        "",
    ],
)
def test_strip_imitated_time_id_header_keeps_other_text(raw):
    assert strip_imitated_message_header(raw) == raw


def test_sanitize_assistant_content_preserves_think_and_tool_call():
    content = [
        {"type": "think", "think": f"{SCREENSHOT_HEADER} 思考"},
        {"type": "text", "text": f"{SCREENSHOT_HEADER} 出处是萌百「洛蒂娅」"},
        {
            "type": "tool_call",
            "id": "call-1",
            "function": {"name": "search", "arguments": '{"q": "洛蒂娅"}'},
        },
    ]
    original = [dict(item) for item in content]

    cleaned = sanitize_assistant_content(content)

    assert cleaned[0] == original[0]
    assert cleaned[1]["text"] == "出处是萌百「洛蒂娅」"
    assert cleaned[2] == original[2]
    assert content == original


def test_sanitize_assistant_content_handles_string_content():
    assert sanitize_assistant_content(f"{SCREENSHOT_HEADER} 正文") == "正文"
    assert sanitize_assistant_content("普通正文") == "普通正文"


@pytest.fixture
def ledger(tmp_path):
    config = SimpleNamespace(
        max_conversation_tokens=0,
        context_compression_threshold=0.8,
        context_content_retain_tokens=100,
        context_forgetting_timeout=0,
    )
    value = ConversationLedger(config, tmp_path)
    yield value
    value.close()


def test_ledger_sanitizes_assistant_on_write_without_mutating_input(ledger):
    chat_id = "aiocqhttp:GroupMessage:1001"
    original = {
        "role": "assistant",
        "content": f"{SCREENSHOT_HEADER} 出处是萌百「洛蒂娅」",
        "timestamp": 1.0,
        "cost": 0.1,
    }

    ledger.add_messages(
        chat_id,
        [
            original,
            {
                "role": "user",
                "content": f"{SCREENSHOT_HEADER} 用户消息不清洗",
                "timestamp": 2.0,
                "cost": 0.1,
            },
        ],
    )

    stored = ledger.get_all_messages(chat_id)
    assistant = next(message for message in stored if message["role"] == "assistant")
    user = next(message for message in stored if message["role"] == "user")
    assert assistant["content"] == "出处是萌百「洛蒂娅」"
    assert user["content"] == f"{SCREENSHOT_HEADER} 用户消息不清洗"
    assert original["content"] == f"{SCREENSHOT_HEADER} 出处是萌百「洛蒂娅」"


def test_front_desk_injects_format_instruction_without_replacing_system_prompt():
    front = object.__new__(FrontDesk)
    req = SimpleNamespace(contexts=[], prompt="p", system_prompt="BASE SYSTEM")

    front._update_request(req, [], "", "bot")

    assert req.system_prompt.startswith("BASE SYSTEM")
    assert FrontDesk.FORMAT_INSTRUCTION in req.system_prompt
